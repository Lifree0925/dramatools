"""TikTok 短剧题材标签的离线中英映射。

题材由榜单接口自由给值，可能新增或大小写不一；未命中的标签保留英文原文，
避免翻译表滞后时把数据吞掉。
"""

from __future__ import annotations

THEMES_ZH: dict[str, str] = {
    "mistaken identities": "身份误会",
    "family & ethics": "家族伦理",
    "family and ethics": "家族伦理",
    "family feud": "家族恩怨",
    "family daily life": "家庭日常",
    "revenge": "复仇",
    "betrayal": "背叛",
    "married life": "婚后生活",
    "contract lovers": "契约恋人",
    "reconciliation": "和解复合",
    "romantic complications": "情感纠葛",
    "superior and inferior": "地位悬殊",
    "city": "都市",
    "fantasy": "奇幻",
    "cultivation": "修真",
    "celebrity": "娱乐圈",
    "workplace": "职场",
    "werewolf": "狼人",
    "martial arts": "武侠",
    "survival": "生存",
    "vampire": "吸血鬼",
    "high society": "上流社会",
    "urban life": "都市生活",
    "royal court": "宫廷",
    "rural life": "乡村生活",
    "aristocracy": "贵族",
    "system quests": "系统任务",
    "rags to riches": "草根逆袭",
    "post-apocalyptic": "末世",
    "post apocalyptic": "末世",
    "infinite worlds": "无限世界",
    "adventure": "冒险",
    "mystery": "悬疑",
    "sudden wealth": "一夜暴富",
    "action": "动作",
    "tangled romance": "虐恋纠葛",
    "emotional turmoil": "情感风暴",
    "romance": "爱情",
    "comedy": "喜剧",
    "drama": "剧情",
    "thriller": "惊悚",
    "suspense": "悬疑",
    "horror": "恐怖",
    "sci-fi": "科幻",
    "sci fi": "科幻",
    "time travel": "穿越",
    "rebirth": "重生",
    "sweet love": "甜宠",
    "billionaire": "亿万富豪",
    "ceo": "总裁",
    "idol": "偶像",
    "campus": "校园",
    "magic": "魔法",
    "historical": "古装",
    "crime": "犯罪",
    "war": "战争",
    "family": "家庭",
    "friendship": "友情",
    "coming of age": "成长",
}


def translate_theme(theme: str) -> str:
    return THEMES_ZH.get(theme.strip().lower(), theme)


def translate_themes(themes: list[str] | None) -> list[str]:
    """与 themes 等长输出，保证前端按同一索引渲染中英标签。"""
    return [translate_theme(theme) for theme in themes or []]
