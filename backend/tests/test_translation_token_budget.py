# ruff: noqa: S101
"""Token 估算与裁剪测试：1:1 移植参照 token_budget.rs 末尾 tests 模块的 3 个用例。"""

from app.translation.token_budget import budget_trim, estimate_tokens


def test_estimate_tokens() -> None:
    # 纯中文：cjk 4 + other 兜底 1
    assert estimate_tokens("中文对白") == 5
    assert estimate_tokens("") == 1
    assert estimate_tokens("abcdefgh") == 2
    assert estimate_tokens("中a") == 2


def test_budget_trim_tail() -> None:
    parts = [
        ("a", "中文"),  # 2 + 兜底 1 = 3
        ("b", "english text"),  # 3
        ("c", "结尾"),  # 2 + 兜底 1 = 3
    ]
    kept, dropped = budget_trim(parts, 6)
    assert kept == ["中文", "english text"]
    assert dropped == ["c"]


def test_budget_trim_exact_fit() -> None:
    parts = [
        ("a", "中文"),  # 3
        ("b", "结尾"),  # 3
    ]
    kept, dropped = budget_trim(parts, 6)
    assert len(kept) == 2
    assert not dropped
