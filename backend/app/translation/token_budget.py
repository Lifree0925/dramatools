"""Token 粗估算（从 mangatrans token_budget.rs 逐行移植）。

中文按字符计，英文按 4 字符 1 token，估算值不代替模型实际限制。
"""


def estimate_tokens(text: str) -> int:
    """中文（CJK 统一表意文字区）按字符计，其余按 4 字符 1 token。"""
    cjk = sum(1 for char in text if 0x4E00 <= ord(char) <= 0x9FFF)
    other = len(text) - cjk
    return cjk + max(other // 4, 1)


def budget_trim(parts: list[tuple[str, str]], limit: int) -> tuple[list[str], list[str]]:
    """按顺序保留不超过 limit 的部分，返回 (保留文本列表, 被裁剪名称列表)。"""
    kept: list[str] = []
    dropped: list[str] = []
    total = 0
    for name, text in parts:
        tokens = estimate_tokens(text)
        if total + tokens <= limit:
            kept.append(text)
            total += tokens
        else:
            dropped.append(name)
    return kept, dropped
