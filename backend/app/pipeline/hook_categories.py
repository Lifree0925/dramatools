"""钩子六分类词表：prompt 与统计代码共用。

独立成轻量模块，让只读词表的 API（如 reports）不必为常量导入
p2_analyze.schemas 的整条 Pydantic 链。
"""

HOOK_CATEGORIES: tuple[str, ...] = (
    "危机",
    "反转",
    "揭秘",
    "误会",
    "新角色新威胁",
    "情感未决",
)
