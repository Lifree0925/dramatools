"""翻译纯函数测试：移植参照 translation.rs 末尾 tests 模块中不依赖 provider 的用例。

Draft/Polish FakeProvider 两个异步用例留给 P2.3d。
"""

from apps.translation.translation.translation import (
    SCENE_NO_RE,
    TranslationEntryModel,
    align_action_markers,
    draft_prompt_block,
    duplicate_segment_ids,
    estimate_window_output_tokens,
    localize_screenplay_marks,
    locate_problem_segments,
    normalize_translation_entries,
    request_hash_of,
    restore_scene_number,
    should_think_for_window,
    split_action_target,
    validate_window,
)


def entry(segment_id: str, target_text: str, notes: list[str] | None = None) -> TranslationEntryModel:
    return TranslationEntryModel(
        segment_id=segment_id,
        target_text=target_text,
        notes=notes or [],
        ambiguity=[],
    )


def test_localize_screenplay_marks() -> None:
    assert localize_screenplay_marks("A: (O.S.) 你好") == "A: (voice-over) 你好"
    assert localize_screenplay_marks("（画外音）你好") == "(voice-over)你好"
    assert localize_screenplay_marks("(os) hi") == "(voice-over) hi"


def test_restore_scene_number() -> None:
    heading = {"segment_type": "heading", "source_text": "1-2 荒原边缘酒吧"}
    assert restore_scene_number(heading, "INT. BAR") == "1-2 INT. BAR"
    assert restore_scene_number(heading, "1-2 INT. BAR") == "1-2 INT. BAR"
    dialogue = {"segment_type": "dialogue", "source_text": "你好"}
    assert restore_scene_number(dialogue, "Hello") == "Hello"
    assert SCENE_NO_RE.search("1-2 INT. BAR") is not None


def test_split_action_target() -> None:
    src = "△ 她走向门口。\n△ 门开了。"
    tgt = "She walked to the door. The door opened."
    out = split_action_target(src, tgt)
    assert out == "△ She walked to the door.\n△ The door opened."
    # 行数不足时不强行拆分
    assert split_action_target(src, "Short.") == "Short."


def test_align_action_markers() -> None:
    # 原文无标记、译文补了 △：去掉
    assert align_action_markers("暴雨中，她站在门口。", "△ In the rain, she stood at the door.") == (
        "In the rain, she stood at the door."
    )
    # 原文有标记、译文漏了：补回
    assert align_action_markers("△ 她走向门口。", "She walked to the door.") == (
        "△ She walked to the door."
    )
    # 行数不一致不猜测，交给结构校验
    assert align_action_markers("△ 一\n△ 二", "△ One") == "△ One"


def test_normalize_entries_remap_by_order() -> None:
    segments = [
        {"segment_id": "s1", "source_text": "你好"},
        {"segment_id": "s2", "source_text": "再见"},
    ]
    # 模型臆造 ID：条数一致时按顺序重映射
    entries = [entry("sX", "Hello"), entry("s2", "Goodbye")]
    out = normalize_translation_entries(segments, entries)
    assert len(out) == 2
    assert out[0].segment_id == "s1"
    assert out[0].target_text == "Hello"
    assert out[1].segment_id == "s2"


def test_validate_window_anchors() -> None:
    segments = [
        {
            "segment_id": "s1",
            "segment_type": "dialogue",
            "speaker_name": "林小满",
            "source_text": "林小满：我们走吧。",
        }
    ]
    speaker_map = {"林小满": "Xiaoman"}
    good = [entry("s1", "XIAOMAN: Let's go.")]
    assert validate_window(segments, good, speaker_map) == []
    # 缺少角色标签
    bad = [entry("s1", "Let's go.")]
    errors = validate_window(segments, bad, speaker_map)
    assert any("对白缺少角色标签" in error for error in errors)
    # 缺失 segment
    missing = [entry("s2", "Let's go.")]
    errors = validate_window(segments, missing, speaker_map)
    assert any("缺失 segment" in error for error in errors)


def test_validate_window_scene_marker() -> None:
    segments = [
        {
            "segment_id": "h1",
            "segment_type": "heading",
            "speaker_name": None,
            "source_text": "1-2 荒原边缘酒吧",
        }
    ]
    bad = [entry("h1", "Wasteland Edge Bar")]
    errors = validate_window(segments, bad)
    assert any("场景号丢失" in error for error in errors)


def test_duplicate_segment_ids() -> None:
    segments = [
        {"segment_id": "s1", "segment_type": "dialogue", "source_text": "甲：走。"},
        {"segment_id": "s2", "segment_type": "dialogue", "source_text": "乙：跑！"},
    ]
    same_text = "Let's go now, we must leave this place immediately."
    translations = [entry("s1", same_text), entry("s2", same_text)]
    assert len(duplicate_segment_ids(translations, segments)) == 2
    # 相同原文的重复台词是合法现象
    segments2 = [
        {"segment_id": "s1", "segment_type": "dialogue", "source_text": "走。"},
        {"segment_id": "s2", "segment_type": "dialogue", "source_text": "走。"},
    ]
    assert duplicate_segment_ids(translations, segments2) == set()


def test_draft_prompt_block_compact() -> None:
    draft = [entry("s1", "Hello", notes=["n1"])]
    block = draft_prompt_block(draft)
    assert "[FAITHFUL DRAFT]" in block
    assert "notes" not in block
    assert '"target_text":"Hello"' in block


def test_estimate_window_output_tokens() -> None:
    assert estimate_window_output_tokens(0) == 2048
    assert estimate_window_output_tokens(1000) == 2800
    assert estimate_window_output_tokens(100_000) == 60000


def test_should_think_for_window() -> None:
    assert should_think_for_window(6000) is True
    assert should_think_for_window(6001) is False


def test_locate_problem_segments() -> None:
    segments = [
        {"segment_id": "s1", "segment_type": "dialogue", "source_text": "甲：走。"},
        {"segment_id": "s2", "segment_type": "dialogue", "source_text": "乙：跑！"},
    ]
    translations = [entry("s1", "A: Hello.")]
    assert locate_problem_segments(segments, translations) == {"s2"}


def test_request_hash_deterministic() -> None:
    segments = [{"segment_id": "s1"}, {"segment_id": "s2"}]
    snapshot = {"knowledge_ids": ["k1"]}
    h1 = request_hash_of(segments, snapshot, "m", "v1")
    h2 = request_hash_of(segments, snapshot, "m", "v1")
    assert h1 == h2
    assert len(h1) == 64
