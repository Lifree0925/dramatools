"""凭证存储文件后端与密文 token 的离线验证。"""

import os
from pathlib import Path

import pytest

from app.core.config import settings
from app.services import secret_store


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # secret_dir 已由 tests/conftest.py 隔离；data_dir 放到子目录，才能验证
    # 密钥文件没有混进密文库所在目录
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")


def test_set_get_roundtrip() -> None:
    secret_store.set_secret("a", "sk-123")
    assert secret_store.get_secret("a") == "sk-123"


def test_get_missing_returns_none() -> None:
    assert secret_store.get_secret("missing") is None


def test_overwrite() -> None:
    secret_store.set_secret("a", "old")
    secret_store.set_secret("a", "new")
    assert secret_store.get_secret("a") == "new"


def test_delete() -> None:
    secret_store.set_secret("a", "sk-123")
    secret_store.delete_secret("a")
    assert secret_store.get_secret("a") is None


def test_store_file_permissions() -> None:
    secret_store.set_secret("a", "sk-123")
    store = settings.data_dir / "secret_keys.json"
    key = settings.secret_dir / "secret.key"
    assert os.stat(store).st_mode & 0o777 == 0o600
    assert os.stat(key).st_mode & 0o777 == 0o600


def test_key_outside_data_dir() -> None:
    secret_store.set_secret("a", "sk-123")
    assert [path.name for path in settings.data_dir.iterdir()] == ["secret_keys.json"]
    assert not (settings.data_dir / "secret.key").exists()


def test_token_roundtrip() -> None:
    token = secret_store.encrypt_token("sk-token")
    assert token.startswith("enc:v1:")
    assert secret_store.decrypt_token(token) == "sk-token"
    assert secret_store.encrypt_token("") == ""
    assert secret_store.decrypt_token("") == ""


def test_token_tamper_detected() -> None:
    token = secret_store.encrypt_token("sk-token")
    head, _, ciphertext = token.rpartition(":")
    tampered = ("B" if ciphertext[0] == "A" else "A") + ciphertext[1:]
    assert secret_store.decrypt_token(f"{head}:{tampered}") == ""
    assert secret_store.decrypt_token("sk-plaintext") == "sk-plaintext"


def test_secret_dir_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_store.set_secret("a", "sk-123")
    monkeypatch.setattr(settings, "secret_dir", tmp_path / "another-secret")
    assert secret_store.get_secret("a") is None


def test_concurrent_set_does_not_lose_updates() -> None:
    """文件降级路径读-改-写有锁保护：多线程同时写不同条目不能互相覆盖。"""
    import threading

    errors: list[Exception] = []

    def _writer(name: str, value: str) -> None:
        try:
            for _ in range(20):
                secret_store.set_secret(name, value)
        except Exception as exc:  # noqa: BLE001 测试中任何异常都归集断言
            errors.append(exc)

    threads = [
        threading.Thread(target=_writer, args=(f"key-{i}", f"value-{i}"))
        for i in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    for i in range(8):
        assert secret_store.get_secret(f"key-{i}") == f"value-{i}"
