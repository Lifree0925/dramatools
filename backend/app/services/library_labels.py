"""爆款库分组名称：本地导入、链接下载等来源分组允许用户改名。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from app.core.config import settings

_LABELS_FILE = "library_labels.json"
_MAX_TITLE = 100


def _labels_path() -> Path:
    return settings.data_dir / _LABELS_FILE


def load_library_labels() -> dict[str, str]:
    path = _labels_path()
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        str(key): str(value).strip()[:_MAX_TITLE]
        for key, value in payload.items()
        if isinstance(key, str)
        and isinstance(value, str)
        and value.strip()
    }


def save_library_label(key: str, title: str) -> dict[str, str]:
    """按分组键保存显示名；只允许来源分组键，避免任意键污染配置。"""

    key = (key or "").strip()
    title = (title or "").strip()
    if not key.startswith("source-") or len(key) > 40:
        raise ValueError("分组键不合法")
    if not title:
        raise ValueError("分组名称不能为空")

    labels = load_library_labels()
    labels[key] = title[:_MAX_TITLE]
    path = _labels_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, prefix=".library-labels-", encoding="utf-8", delete=False
    ) as handle:
        tmp = Path(handle.name)
        try:
            json.dump(labels, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    return labels
