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

SERVICE = "dramatear"
_TOKEN_PREFIX = "enc:v1:"  # noqa: S105 加密令牌版本前缀，不是口令

_backend: str | None = None  # "keyring" | "file"，进程内固定
# FastAPI 的 sync 端点跑在线程池里，多请求会并发做读-改-写；串行化避免丢更新
_store_lock = threading.Lock()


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


def get_secret(name: str) -> str | None:
    if _choose_backend() == "keyring":
        import keyring

        try:
            return keyring.get_password(SERVICE, name)
        except Exception:
            # 无桌面会话时 SecretService 抛的是 DBus/secretstorage 异常而非
            # KeyringError；读写都回落到文件库，才不至于刚保存的 Key 取不到
            pass
    with _store_lock:
        entry = _load_store().get(name)
    return _decrypt(entry) if entry is not None else None


def set_secret(name: str, value: str) -> None:
    if _choose_backend() == "keyring":
        import keyring

        try:
            keyring.set_password(SERVICE, name, value)
            return
        except Exception:
            # 同 get_secret：keyring 当前不可写时改用文件库，保证功能可用
            pass
    with _store_lock:
        store = _load_store()
        store[name] = _encrypt(value)
        _save_store(store)


def delete_secret(name: str) -> None:
    if _choose_backend() == "keyring":
        import keyring

        try:
            keyring.delete_password(SERVICE, name)
            return
        except Exception:
            # 条目不存在（PasswordDeleteError）或后端不可用时继续清理文件库，
            # 避免删除后重读被残留的降级条目“复活”
            pass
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
