# ruff: noqa: S101
"""术语匹配测试：1:1 移植参照 term_match.rs 末尾 tests 模块的 11 个用例。"""

from app.translation.term_match import (
    CONTEXTUAL,
    EXACT,
    auto_variants,
    build_speaker_map,
    build_term_records,
    canonicalize_exact_terms,
    case_drifted,
    enforcement_for,
    expected_speakers,
    forced_term_specs,
    is_address_form,
    is_descriptive_place,
    is_generic_source,
    normalize,
    select_source_matches,
    target_hits_term,
)


def entry(
    id: str,
    item_type: str,
    canonical: str,
    aliases: list[str],
    data: dict,
) -> dict:
    return {
        "id": id,
        "item_type": item_type,
        "canonical_key": canonical,
        "aliases": aliases,
        "data": data,
    }


def test_normalize_nfkc_and_casefold() -> None:
    assert normalize("Ｗolf") == "wolf"
    assert normalize("Straße") == "strasse"
    assert normalize("Van Helsing") == "van helsing"


def test_generic_and_address_forms() -> None:
    assert is_generic_source("酒吧")
    assert is_generic_source("")
    assert is_generic_source("剑")
    assert not is_generic_source("荒原边缘酒吧")
    assert is_address_form("Richard先生")
    assert is_address_form("Helen夫人")
    assert not is_address_form("先生")


def test_enforcement_policies() -> None:
    proper = {"term_kind": "proper_name", "translation": "Sterling"}
    assert enforcement_for("斯特林", proper) == EXACT
    noun = {"term_kind": "common_noun", "translation": "bar"}
    assert enforcement_for("酒吧", noun) == CONTEXTUAL
    # 泛词即使被误标 place 也不能获得强制权
    misc = {"term_kind": "place", "translation": "The Bar"}
    assert enforcement_for("酒吧", misc) == CONTEXTUAL
    # 标题词兜底
    legacy = {"translation": "Wolf King"}
    assert enforcement_for("狼王", legacy) == EXACT
    # 旧数据无 term_kind：保守兜底
    old = {"translation": "Sword"}
    assert enforcement_for("长剑", old) == CONTEXTUAL


def test_descriptive_place() -> None:
    assert is_descriptive_place("城郊废弃酒庄地下室", "place")
    assert is_descriptive_place("二楼露天阳台", "")
    # 少于 6 字符不判描述性地点
    assert not is_descriptive_place("二楼走廊", "")
    assert not is_descriptive_place("Sterling Manor", "place")
    assert not is_descriptive_place("荒原边缘酒吧", "place")
    assert not is_descriptive_place("酒吧", "place")


def test_auto_variants() -> None:
    variants = auto_variants("Wolf King", [])
    assert "Wolf Kings" in variants
    assert "Wolf King's" in variants
    variants = auto_variants("Van Helsing Family", [])
    assert "Van Helsing" in variants
    variants = auto_variants("Blood Clan", [])
    assert "Blood" not in variants
    variants = auto_variants("Lily", [])
    assert "Lilies" in variants
    variants = auto_variants("werewolf", [])
    assert "werewolves" in variants
    variants = auto_variants("wolf", [])
    assert "wolves" in variants
    # 中文译名不生成变体
    variants = auto_variants("狼王", [])
    assert variants == []


def test_target_hits_term_word_boundary() -> None:
    assert target_hits_term("The Wolf King arrives", "Wolf King", []) == "Wolf King"
    # 词边界：wolf 不应命中 wolfhound
    assert target_hits_term("a wolfhound runs", "wolf", []) == ""
    assert target_hits_term("The wolves attacked", "wolf", []) == "wolves"
    assert case_drifted("wolf king arrives", "Wolf King", [])
    assert not case_drifted("Wolf King arrives", "Wolf King", [])


def test_build_term_records_merge_short_and_long_place() -> None:
    entries = [
        entry(
            "k1",
            "term",
            "荒原边缘酒吧",
            ["边缘酒吧"],
            {"term_kind": "place", "translation": "Wasteland Edge Bar"},
        ),
        entry(
            "k2",
            "term",
            "边缘酒吧",
            [],
            {"term_kind": "place", "translation": "Edge Bar"},
        ),
    ]
    records = build_term_records(entries)
    merged = next(record for record in records if record.id == "k2")
    assert merged.merged_into == "k1"
    long = next(record for record in records if record.id == "k1")
    assert "边缘酒吧" in long.source_forms


def test_build_term_records_child_place_prefix_fix() -> None:
    entries = [
        entry(
            "p",
            "term",
            "Valentine古堡",
            [],
            {"term_kind": "place", "translation": "Valentine Castle"},
        ),
        entry(
            "c",
            "term",
            "Valentine古堡地牢",
            [],
            {"term_kind": "place", "translation": "Valentin Castle Dungeon"},
        ),
    ]
    records = build_term_records(entries)
    child = next(record for record in records if record.id == "c")
    assert child.en == "Valentine Castle Dungeon"


def test_select_source_matches_longest_first_and_ambiguity() -> None:
    records = build_term_records(
        [
            entry(
                "k1",
                "term",
                "荒原边缘酒吧",
                [],
                {"term_kind": "place", "translation": "Wasteland Edge Bar"},
            ),
            entry(
                "k2",
                "term",
                "酒吧",
                [],
                {"term_kind": "common_noun", "translation": "bar"},
            ),
        ]
    )
    text = "他们来到荒原边缘酒吧。"
    matches = select_source_matches(records, text)
    # 泛词「酒吧」虽然也出现（在长词内部），但被最长匹配占位覆盖
    assert len(matches) == 1
    assert matches[0].canonical == "荒原边缘酒吧"
    assert matches[0].force
    # 同一词形映射多实体 → 歧义丢弃（构造两个同词形不同译名的实体）
    ambiguous = build_term_records(
        [
            entry(
                "a",
                "term",
                "月光",
                [],
                {"term_kind": "item", "translation": "Moonlight"},
            ),
            entry(
                "b",
                "term",
                "月光",
                [],
                {"term_kind": "item", "translation": "Lunar Glow"},
            ),
        ]
    )
    hits = select_source_matches(ambiguous, "月光下")
    # 词形相同但译名不同：除 canonical 命中外的词形冲突全部歧义丢弃
    # canonical 本身相同（两个记录 canonical 一致），命中 canonical 的两条候选
    # 因译名不同且都非唯一 canonical 命中而丢弃
    assert hits == []


def test_forced_term_specs_and_canonicalize() -> None:
    records = build_term_records(
        [
            entry(
                "k1",
                "term",
                "荒原边缘酒吧",
                ["边缘酒吧"],
                {"term_kind": "place", "translation": "Wasteland Edge Bar"},
            )
        ]
    )
    text = "我们去了边缘酒吧。"
    specs = forced_term_specs(records, text)
    assert "边缘酒吧" in specs
    fixed = canonicalize_exact_terms("We went to wasteland edge bar.", specs)
    assert fixed == "We went to Wasteland Edge Bar."


def test_speaker_map_and_expected_speakers() -> None:
    entries = [
        entry("c1", "character", "林小满", ["小满"], {"translation": "Xiaoman"}),
        entry("c2", "character", "陆沉", [], {"translation": "Lucen"}),
        entry("c3", "character", "苏晚", ["小姐", "晚晚"], {"translation": "Su Wan"}),
        entry("c4", "character", "沈清", ["小姐"], {"translation": "Shen Qing"}),
    ]
    mapping = build_speaker_map(entries)
    assert mapping.get(normalize("小满")) == "Xiaoman"
    # 唯一别名参与映射
    assert mapping.get(normalize("晚晚")) == "Su Wan"
    # 多角色共享的别名（「小姐」）不参与身份校验
    assert mapping.get(normalize("小姐")) is None
    expected = expected_speakers("小满/陆沉", mapping)
    assert len(expected) == 2
    assert "Xiaoman" in expected
    assert "Lucen" in expected
    assert expected_speakers("路人甲", mapping) == set()
