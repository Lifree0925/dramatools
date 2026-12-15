"""上下文构建测试：1:1 移植参照 context_builder.rs tests 模块中与
build_project_bible / build_context 相关的 4 个用例。

参照另有 2 个 build_qa_reference 用例；该函数属后续 QA 阶段，本阶段未移植，
因此对应测试一并跳过。
"""

from apps.translation.translation.context_builder import (
    DEFAULT_BUDGET,
    build_context,
    build_project_bible,
)


def term_entry(id: str, canonical: str, en: str, kind: str) -> dict:
    return {
        "id": id,
        "item_type": "term",
        "canonical_key": canonical,
        "aliases": [],
        "data": {"translation": en, "term_kind": kind},
    }


def char_entry(id: str, canonical: str, aliases: list[str], data: dict) -> dict:
    return {
        "id": id,
        "item_type": "character",
        "canonical_key": canonical,
        "aliases": aliases,
        "data": data,
    }


def segment(id: str, no: int, speaker: str, text: str) -> dict:
    return {
        "segment_id": id,
        "segment_no": no,
        "segment_type": "dialogue",
        "speaker_name": speaker,
        "source_text": text,
    }


def test_build_project_bible_stable() -> None:
    knowledge = [
        char_entry(
            "c1",
            "林小满",
            ["小满"],
            {"translation": "Xiaoman", "personality": "乐观"},
        ),
        term_entry("t1", "荒原边缘酒吧", "Wasteland Edge Bar", "place"),
    ]
    style = {
        "dialogue_register": "natural",
        "capitalization_rules": "title case",
        "_version": 3,
    }
    bible = build_project_bible(knowledge, style, False)
    assert "[PROJECT BIBLE" in bible
    assert "林小满 => Xiaoman" in bible
    assert "荒原边缘酒吧 => Wasteland Edge Bar" in bible
    assert "[STYLE GUIDE]" in bible
    assert "dialogue_register" in bible
    # 稳定前缀逐字节一致（确定性序列化）
    bible2 = build_project_bible(knowledge, style, False)
    assert bible == bible2


def test_build_context_matches_window() -> None:
    knowledge = [
        char_entry(
            "c1",
            "林小满",
            ["小满"],
            {
                "translation": "Xiaoman",
                "speech_style": "轻快",
                "personality": "乐观",
            },
        ),
        # 窗口外角色不应进入上下文
        char_entry("c2", "陆沉", [], {"translation": "Lucen"}),
        term_entry("t1", "荒原边缘酒吧", "Wasteland Edge Bar", "place"),
    ]
    segments = [segment("s1", 1, "林小满", "我们去了荒原边缘酒吧。")]
    result = build_context(
        segments,
        None,
        knowledge,
        None,
        None,
        None,
        None,
        None,
        "",
        "",
        "",
        DEFAULT_BUDGET,
        0,
        False,
        False,
    )
    prompt = result.prompt_text
    assert "SOURCE SEGMENTS" in prompt
    # APPROVED CHARACTERS / FORCED TERMS 为紧凑 JSON 块
    assert "林小满" in prompt
    assert "Xiaoman" in prompt
    assert "荒原边缘酒吧" in prompt
    assert "Wasteland Edge Bar" in prompt
    # 窗口外角色不出现
    assert "陆沉" not in prompt
    report = result.report
    assert report["matched_characters"] == ["林小满"]
    assert report["matched_terms"] == ["荒原边缘酒吧"]


def test_build_context_draft_only_no_voice() -> None:
    knowledge = [
        char_entry(
            "c1",
            "林小满",
            [],
            {"translation": "Xiaoman", "speech_style": "轻快"},
        )
    ]
    segments = [segment("s1", 1, "林小满", "你好。")]
    result = build_context(
        segments,
        None,
        knowledge,
        None,
        None,
        None,
        None,
        None,
        "",
        "",
        "",
        DEFAULT_BUDGET,
        0,
        False,
        True,  # draft_only
    )
    # Draft 不携带声音卡与角色档案
    assert "SPEAKER VOICE" not in result.prompt_text
    assert "CHARACTER PROFILES" not in result.prompt_text
    assert "林小满" in result.prompt_text
    assert "Xiaoman" in result.prompt_text


def test_prev_block_labeled_as_translation() -> None:
    segments = [segment("s1", 1, "林小满", "你好。")]
    result = build_context(
        segments,
        None,
        [],
        None,
        None,
        None,
        None,
        None,
        "",
        "Hello from the previous window.",
        "后一章的中文源文",
        DEFAULT_BUDGET,
        0,
        False,
        False,
    )
    prompt = result.prompt_text
    # 前窗块是英文译文，标签必须与 NEXT（真源文）区分，避免模型误判语言方向
    assert "[PREVIOUS WINDOW TRANSLATION (context only, do not translate)]" in prompt
    assert "Hello from the previous window." in prompt
    assert "[NEXT SOURCE (context only, do not translate)]" in prompt
    assert "[PREV SOURCE" not in prompt


def test_storyline_id_recorded_in_snapshot() -> None:
    segments = [segment("s1", 1, "林小满", "你好。")]
    storyline = {
        "id": "story-1",
        "chapter_no": 1,
        "summary": "本章摘要",
        "key_events": ["事件一"],
        "prior_deps": [],
        "foreshadowing": [],
        "character_states": {},
    }
    result = build_context(
        segments,
        None,
        [],
        None,
        None,
        storyline,
        None,
        None,
        "",
        "",
        "",
        DEFAULT_BUDGET,
        0,
        False,
        False,
    )
    assert "CHAPTER STORYLINE" in result.prompt_text
    # 剧情卡 id 同时进 storyline_id 与 knowledge_ids，保证编辑能触发 stale
    assert result.snapshot["storyline_id"] == "story-1"
    assert "story-1" in result.snapshot["knowledge_ids"]


def test_build_context_trim_on_budget() -> None:
    knowledge = [
        char_entry(
            "c1",
            "林小满",
            [],
            {"translation": "Xiaoman", "speech_style": "轻快"},
        ),
        term_entry("t1", "荒原边缘酒吧", "Wasteland Edge Bar", "place"),
    ]
    segments = [segment("s1", 1, "林小满", "我们去了荒原边缘酒吧。")]
    # 极小预算：非核心块应被裁剪（effective_budget = max(原文, budget)）
    result = build_context(
        segments,
        None,
        knowledge,
        None,
        {"tense": "present", "pending": "林小满的伤口"},
        None,
        None,
        None,
        "",
        "",
        "",
        50,
        0,
        False,
        False,
    )
    report = result.report
    trimmed = report["trimmed"]
    # carry-over 是裁剪最低优先级，极小预算下应被裁掉
    assert "carry_over" in trimmed
    # 原文永远保留
    assert "SOURCE SEGMENTS" in result.prompt_text
