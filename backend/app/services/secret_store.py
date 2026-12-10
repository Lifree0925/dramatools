"""模型 API Key 的凭证存储。

Windows 正式环境走系统凭据管理器；无凭据守护进程的环境（WSL2/CI）
keyring 不可用或只剩明文后端，降级为本地加密文件（AES-GCM）。后端
选择在进程内固定，避免同一进程内读写落到两个库导致取不到值。
"""

from __future__ import annotations

import base64
import json
import os
import threading
from pathlib import Path

from app.core.config import settings

# keyring 与 cryptography 都只在实际读写凭证时用到；本模块在启动链上
# （api/model_services），顶层导入会白付约 15ms（PyInstaller 下更多），
# 因此全部改为函数内惰性导入。

SERVICE = "dramatools"
LEGACY_SERVICE = "dramatear"
_TOKEN_PREFIX = "enc:v1:"  # noqa: S105 加密令牌版本前缀，不是口令

_backend: str | None = None  # "keyring" | "file"，进程内固定
# FastAPI 的 sync 端点跑在线程池里，多请求会并发做读-改-写；串行化避免丢更新
_store_lock = threading.Lock()
_migrated = False


def _choose_backend() -> str:
    global _backend
    override = getattr(settings, "credential_backend", "")
    if override in ("keyring", "file"):
        _backend = override
        return _backend
    if _backend is None:
        import keyring
        from keyring.errors import KeyringError

        name = ""
        module = ""
        try:
            backend = keyring.get_keyring()
            name = type(backend).__name__
            module = type(backend).__module__
        except KeyringError:
            name = ""
        # PlaintextKeyring 是明文文件，fail/null 是空实现，都不提供保护；
        # keyring 25 的 fail 后端类名同样是 "Keyring"，只能靠模块名区分
        unusable = (
            not name
            or "Plaintext" in name
            or name == "Fail"
            or module.endswith((".fail", ".null"))
        )
        _backend = "file" if unusable else "keyring"
    return _backend


def _legacy_secret_names() -> list[str]:
    names = ["settings/default", "settings/asr"]
    try:
        # 服务与分层覆盖的 Key 名存在库里，惰性导入避免拖慢启动链。
        from app.core.database import SessionLocal
        from app.models.model_service import ModelService
        from app.models.settings import ModelSettings

        with SessionLocal() as session:
            names.extend(
                f"service/{row_id}" for (row_id,) in session.query(ModelService.id).all()
            )
            row = session.get(ModelSettings, 1)
            overrides = row.layer_overrides if row is not None else None
            if isinstance(overrides, dict):
                names.extend(f"layer/{key}" for key in overrides)
    except Exception as exc:
        print(f"[secret] 读取旧凭据迁移名单失败，仅迁移默认项：{exc}", flush=True)
    return names


_KEYRING_TIMEOUT = object()


def _keyring_op_bounded(func, *args, timeout: float = 3.0):
    """在守护线程里执行 keyring 调用并限时等待；超时返回 _KEYRING_TIMEOUT。

    无 secret service 守护进程的环境（如 WSL2 仅有会话 DBus 时）里，
    get_password 会卡在 DBus 服务激活上无限阻塞，启动链不能为此卡死。
    超时后残留的守护线程不影响进程退出。
    """
    result: list = []

    def _run() -> None:
        try:
            result.append(("ok", func(*args)))
        except Exception as exc:  # 异常带回主线程统一处理，不在此线程消化
            result.append(("err", exc))

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(timeout)
    if not result:
        return _KEYRING_TIMEOUT
    kind, value = result[0]
    if kind == "err":
        raise value
    return value


def migrate_legacy_secrets() -> None:
    """服务名随产品改名，老 API Key 需要一次性搬到新服务名下。"""
    global _migrated
    with _store_lock:
        if _migrated:
            return
        _migrated = True
        if _choose_backend() == "file":
            legacy_dir = settings.secret_dir.parent / "dramatear"
            if legacy_dir.is_dir() and not settings.secret_dir.exists():
                try:
                    legacy_dir.rename(settings.secret_dir)
                except Exception as exc:
                    # 迁移失败只告警：文件密文库随数据目录迁移，仍可继续启动。
                    print(
                        f"[secret] 旧密钥目录迁移失败 {legacy_dir} -> {settings.secret_dir}: {exc}",
                        flush=True,
                    )
            return
        try:
            import keyring
        except Exception as exc:
            print(f"[secret] keyring 不可用，跳过旧凭据迁移：{exc}", flush=True)
            return
        try:
            probe = _keyring_op_bounded(
                keyring.get_password, LEGACY_SERVICE, "settings/default"
            )
        except Exception as exc:
            print(f"[secret] keyring 探测失败，跳过旧凭据迁移：{exc}", flush=True)
            return
        if probe is _KEYRING_TIMEOUT:
            print("[secret] keyring 无响应（无 secret service），跳过旧凭据迁移", flush=True)
            return
        for name in _legacy_secret_names():
            try:
                old_value = _keyring_op_bounded(
                    keyring.get_password, LEGACY_SERVICE, name
                )
                if old_value is _KEYRING_TIMEOUT:
                    print("[secret] keyring 无响应，中止旧凭据迁移", flush=True)
                    return
                if old_value is None:
                    continue
                if keyring.get_password(SERVICE, name) is not None:
                    continue
                keyring.set_password(SERVICE, name, str(old_value))
                keyring.delete_password(LEGACY_SERVICE, name)
            except Exception as exc:
                print(f"[secret] 旧凭据迁移失败 {name}: {exc}", flush=True)


def _key_path() -> Path:
    path = settings.secret_dir / "secret.key"
    if not path.is_file():
        settings.secret_dir.mkdir(parents=True, exist_ok=True)
        # 直接以 0600 创建，避免默认 umask 下密钥有一段时间对同机其他用户可读
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # 并发首次启动时由先到者生成，后来者复用同一把密钥
            pass
        else:
            with os.fdopen(fd, "wb") as handle:
                handle.write(os.urandom(32))
    os.chmod(path, 0o600)
    return path


def _machine_key() -> bytes:
    return _key_path().read_bytes()


def _store_path() -> Path:
    return settings.data_dir / "secret_keys.json"


def _load_store() -> dict:
    try:
        data = json.loads(_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_store(data: dict) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # 临时文件 + 原子替换：写一半崩溃不会留下损坏 JSON（否则整库读不出来）；
    # 以 0600 打开再写，避免密文库短暂沿用默认 umask 权限
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _encrypt(value: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    ciphertext = AESGCM(_machine_key()).encrypt(nonce, value.encode("utf-8"), None)
    return {
        "v": 1,
        "n": base64.b64encode(nonce).decode("ascii"),
        "c": base64.b64encode(ciphertext).decode("ascii"),
    }


def _decrypt(entry: dict) -> str | None:
    if not isinstance(entry, dict) or entry.get("v") != 1:
        return None
    nonce = entry.get("n")
    ciphertext = entry.get("c")
    if not nonce or not ciphertext:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        return AESGCM(_machine_key()).decrypt(
            base64.b64decode(nonce, validate=True),
            base64.b64decode(ciphertext, validate=True),
            None,
        ).decode("utf-8")
    except Exception:
        # 条目损坏、被篡改或换了机器密钥时按未配置处理，避免读取接口整体失败
        return None


_keyring_unhealthy = False
_keyring_flag_lock = threading.Lock()


def _keyring_usable() -> bool:
    """进程内粘性判定：keyring 一旦无响应，后续调用直接走文件库。"""
    with _keyring_flag_lock:
        return not _keyring_unhealthy


def _mark_keyring_unhealthy() -> None:
    global _keyring_unhealthy
    with _keyring_flag_lock:
        if not _keyring_unhealthy:
            _keyring_unhealthy = True
            print("[secret] keyring 无响应，进程内降级为文件库", flush=True)


def _keyring_call(func, *args) -> tuple[str, object]:
    """限时调用 keyring，返回 ("ok", 值) / ("error", None) / ("timeout", None)。

    成功与否必须显式区分：set_password 成功也返回 None，不能拿返回值判定。
    timeout 会触发进程内降级标记。
    """
    try:
        value = _keyring_op_bounded(func, *args)
    except Exception:
        # 无桌面会话时 SecretService 抛的是 DBus/secretstorage 异常而非
        # KeyringError；读写都回落到文件库，才不至于刚保存的 Key 取不到
        return ("error", None)
    if value is _KEYRING_TIMEOUT:
        _mark_keyring_unhealthy()
        return ("timeout", None)
    return ("ok", value)


def get_secret(name: str) -> str | None:
    if _choose_backend() == "keyring" and _keyring_usable():
        import keyring

        status, value = _keyring_call(keyring.get_password, SERVICE, name)
        if status == "ok":
            return value if isinstance(value, str) else None
        # error/timeout 都回落文件库
    with _store_lock:
        entry = _load_store().get(name)
    return _decrypt(entry) if entry is not None else None


def set_secret(name: str, value: str) -> None:
    if _choose_backend() == "keyring" and _keyring_usable():
        import keyring

        status, _ = _keyring_call(keyring.set_password, SERVICE, name, value)
        if status == "ok":
            return
    with _store_lock:
        store = _load_store()
        store[name] = _encrypt(value)
        _save_store(store)


def delete_secret(name: str) -> None:
    if _choose_backend() == "keyring" and _keyring_usable():
        import keyring

        status, _ = _keyring_call(keyring.delete_password, SERVICE, name)
        if status == "ok":
            return
    with _store_lock:
        store = _load_store()
        store.pop(name, None)
        _save_store(store)


def encrypt_token(value: str) -> str:
    if not value:
        return ""
    entry = _encrypt(value)
    return f"{_TOKEN_PREFIX}{entry['n']}:{entry['c']}"


def decrypt_token(token: str) -> str:
    if not token:
        return ""
    if not token.startswith(_TOKEN_PREFIX):
        # 历史明文兼容期由迁移决定是否加密，这里原样透传
        return token
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce_b64, ciphertext_b64 = token[len(_TOKEN_PREFIX):].split(":", 1)
        return AESGCM(_machine_key()).decrypt(
            base64.b64decode(nonce_b64, validate=True),
            base64.b64decode(ciphertext_b64, validate=True),
            None,
        ).decode("utf-8")
    except Exception:
        # 截断、篡改或机器密钥已更换：返回空 Key，调用方按未配置处理，不泄漏明文
        return ""
