# ruff: noqa: S101
# 测试文件用 assert 表达断言，项目未给 tests 目录豁免该规则
"""解析器测试：1:1 移植参照 script_parser.rs 末尾 tests 模块的 4 个用例。"""

from app.translation.parser import parse_script


def test_basic_classification_and_roundtrip() -> None:
    sample = (
        "第一集 初遇\n【咖啡厅·日内】\n林晓：（走进来）你好。\n王强：你是谁？\n\n"
        "（两人对视）\n林晓缓缓开口，说道：\n第二章 重逢\nChapter 3 决裂\n内景 会议室\n"
    )
    result = parse_script(sample)
    assert result.report.coverage_ok
    assert result.report.uncovered_chars == 0
    assert result.report.heading_count >= 5
    assert result.report.dialogue_count == 2
    assert result.report.other_count == 1
    restored = "".join(segment.text for segment in result.segments)
    assert restored == sample


def test_offsets_are_codepoint_based_with_emoji() -> None:
    text = "林晓：你好👋。\n王强：再见。\n"
    result = parse_script(text)
    assert result.report.coverage_ok
    assert result.report.total_chars == len(text)
    restored = "".join(segment.text for segment in result.segments)
    assert restored == text


def test_scene_sep_preserves_coverage() -> None:
    text = "第1集\n林晓：你好。\n---\n王强：再见。\n"
    result = parse_script(text)
    assert result.report.coverage_ok
    restored = "".join(segment.text for segment in result.segments)
    assert restored == text


def test_story_outline_and_front_matter() -> None:
    text = (
        "My Title\n《中文标题》\n故事大纲\n这是开头大纲。\n人物小传\n角色甲，简介。\n"
        "第1集\n1-1 咖啡厅 白天 内\n甲：你好。\n"
    )
    result = parse_script(text)
    assert result.report.coverage_ok
    assert result.report.chapter_count == 1
    assert result.segments[0].seg_type == "narrative"
    assert result.segments[1].seg_type == "outline"
    assert result.segments[2].seg_type == "heading"
    assert result.segments[2].chapter_no == 1


def test_fullwidth_digit_chapter_matches_reference() -> None:
    """参照的 regex crate \d 是 Unicode 语义：全角数字章节必须识别为章节标题。

    对应移植时的差分回归：第１集 在 Rust 参照中分类为 chapter_title。
    """
    text = "第１集 初遇\n林晓：你好。\n"
    result = parse_script(text)
    assert result.report.coverage_ok
    assert result.report.chapter_count == 1
    assert result.segments[0].seg_type == "heading"
    assert result.segments[0].rule_id == "chapter_title"
