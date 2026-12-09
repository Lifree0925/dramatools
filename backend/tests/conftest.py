"""测试隔离：凭证存储强制走文件降级，密钥与密文都落在本用例的 tmp_path。"""

from pathlib import Path

import pytest

from app.core.config import settings
from app.services import secret_store


@pytest.fixture(autouse=True)
def isolated_secret_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "secret_dir", tmp_path / "secret")
    # WSL2/CI 无凭据守护进程：直接钉死文件后端，不走 keyring 探测
    monkeypatch.setattr(secret_store, "_backend", "file")
