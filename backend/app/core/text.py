"""文本类轻量工具：不依赖任何重库，可被启动链模块安全导入。"""

from __future__ import annotations

import re

_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')


def sanitize_filename(title: str, fallback: str) -> str:
    """按 Windows 文件名规则清洗标题：非法字符换空格、去末尾点/空格、限长。"""
    cleaned = "".join(" " if ord(char) < 32 else char for char in title or "")
    cleaned = _INVALID_FILENAME_CHARS.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"[. ]+$", "", cleaned)
    cleaned = cleaned[:120].strip()
    return cleaned or fallback
