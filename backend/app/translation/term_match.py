"""术语匹配与一致性策略（从 mangatrans term_match.rs 逐行移植）。

核心原则：只有专名/头衔/具名实体进入精确强制层；普通名词只作情境参考；
同一词形命中多个实体时歧义丢弃；重叠词形最长匹配优先。

偏移量语义：参照实现用 UTF-8 字节偏移，这里用字符偏移。所有偏移只用于
区间重叠判断、出现位置排序和去重，均只依赖相对顺序，因此语义等价。
"""

import copy
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

EXACT = "exact"
LEXICAL = "lexical"
CONTEXTUAL = "contextual"

# 泛词：不能独立作为「必须逐字使用某译名」的实体。
GENERIC_SOURCE_TERMS: tuple[str, ...] = (
    # 场所/建筑
    "庄园", "大厅", "宴会厅", "主厅", "祭坛", "高台", "高台祭坛", "前院", "后院",
    "大门", "二楼", "地牢", "墓园", "墓地", "修道院", "树林", "森林", "酒吧",
    "房间", "密室", "地下室", "地下密室", "地下堡垒", "堡垒", "山洞", "洞穴", "走廊", "楼梯", "广场",
    "荒原", "城堡", "古堡", "阳台", "后巷", "庭院", "医院", "办公室", "教堂",
    "祈祷室", "实验室", "仓库", "车厢", "池塘", "花园", "卧室", "书房", "厨房",
    "训练场", "会议室", "会客厅", "餐厅", "酒窖", "地下俱乐部", "大堂", "门口",
    "石阶", "祭台", "乱石堆", "乱石坡", "山路", "公路", "屋顶", "窗边", "床边",
    # 概念/物件/群体
    "血脉", "银器", "银剑", "长剑", "剑", "手铐", "匕首", "徽章", "通讯器",
    "吊坠", "契约", "标记", "满月", "月亮", "狼群", "狼人", "吸血鬼", "贵族",
    "卫兵", "护卫", "守卫", "仆人", "侍女", "医生", "刺客", "信使", "战士",
    "长老", "头目", "老大", "管家", "众人", "村民", "村民们", "酒客", "酒客众",
    "围观者", "黑衣人", "黑衣人众", "哨兵", "侍卫", "侍卫们", "守卫们",
    "人类", "女人", "男人", "女孩", "男孩", "老者", "老头", "孩子", "孩童",
    # 泛称组合/场景修饰
    "吸血鬼贵族", "狼人贵族", "贵族们", "地下酒吧", "二楼走廊", "二楼阳台",
    "前庭广场", "家族庄园", "密林", "地牢方向", "古堡祭坛", "吸血鬼古堡祭坛",
    "后山树林", "山间密林", "废弃地牢", "庄园大门", "家族墓园外小路",
    "客房外走廊", "二楼露天阳台", "庄园走廊", "城堡走廊", "地下走廊", "石头走廊",
    "主楼", "庄园主楼", "楼内", "屋内", "门外", "身后", "身旁",
    # 通用经营场所/视觉描述
    "洗车行", "老旧洗车行", "破洗车行", "蓝色药丸", "药丸", "药瓶",
)

# 反复出现、需要固定英文表达的头衔/世界设定词；旧知识条目无 term_kind 时兜底。
EXACT_TITLE_TERMS: tuple[str, ...] = (
    "狼王", "狼后", "女狼王", "阿尔法", "月亮女神", "命定伴侣", "永恒标记",
    "猎魔人", "血族", "猎魔人核心血脉", "核心血脉", "狼王之血", "永恒标记之吻",
    "Van Helsing", "芬里尔", "Fenrir", "Lucian", "Elara", "Talia",
)

PLACE_SUFFIXES: tuple[str, ...] = (
    "庄园", "城堡", "古堡", "别墅", "酒吧", "修道院", "教堂", "墓园", "墓地",
    "森林", "荒林", "树林", "山洞", "洞穴", "密室", "地下室", "地牢", "大厅",
    "宴会厅", "主厅", "祭坛", "祭台", "前院", "后院", "大门", "阳台", "后巷",
    "医院", "办公室", "房间", "走廊", "楼梯", "广场", "营地", "领地", "俱乐部",
    "家族", "家族领地", "部落", "部族", "族", "组织", "教团", "议会", "帮派",
    "阁", "殿", "楼", "堂", "院", "府", "宫", "塔", "寺", "庙",
)

DESCRIPTIVE_PLACE_MARKERS: tuple[str, ...] = (
    "城郊", "郊区", "废弃", "老旧", "破旧", "顶层", "高层", "地下", "地面",
    "露天", "私人", "秘密", "隐蔽", "偏僻", "盘山", "一楼", "二楼", "三楼",
    "主别墅", "核心", "控制", "安全通道", "总统套房", "套房", "临时", "野外",
)

DESCRIPTIVE_PLACE_SUFFIXES: tuple[str, ...] = (
    "庄园", "城堡", "古堡", "别墅", "酒吧", "修道院", "教堂", "墓园", "墓地",
    "森林", "荒林", "树林", "山洞", "洞穴", "密室", "地下室", "地牢", "大厅",
    "宴会厅", "主厅", "祭坛", "祭台", "前院", "后院", "大门", "阳台", "后巷",
    "医院", "办公室", "房间", "走廊", "楼梯", "广场", "营地", "领地", "俱乐部",
    "家族", "家族领地", "部落", "部族", "族", "组织", "教团", "议会", "帮派",
    "阁", "殿", "楼", "堂", "院", "府", "宫", "塔", "寺", "庙",
    "餐厅", "路段", "机房", "控制室", "停车场", "公寓", "基地", "实验室", "露台",
    "休息室", "前台", "接待区", "通道", "楼梯间",
)

IRREGULAR_PLURALS: dict[str, str] = {
    "wolf": "wolves",
    "werewolf": "werewolves",
    "man": "men",
    "woman": "women",
    "child": "children",
    "person": "people",
    "mouse": "mice",
    "tooth": "teeth",
}

ADDRESS_SUFFIXES: tuple[str, ...] = ("先生", "夫人", "小姐", "女士", "太太", "少爷", "老板")

PRONOUN_ALIASES: tuple[str, ...] = ("他", "她", "它", "我", "你", "你们", "我们", "他们", "她们")

# 参照用 to_ascii_lowercase，只转换 ASCII 大写；Python str.lower 会改非 ASCII，
# 对模型写入的 term_kind/enforcement 保持与参照相同的 ASCII 语义。
_ASCII_LOWER_TABLE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def normalize(s: str) -> str:
    """NFKC 归一化 + Unicode casefold（与参照 nfkc + caseless 对齐，ß→ss）。"""
    return unicodedata.normalize("NFKC", s).casefold()


_GENERIC_NORMALIZED = frozenset(normalize(term) for term in GENERIC_SOURCE_TERMS)


def _ascii_lower(value: str) -> str:
    return value.translate(_ASCII_LOWER_TABLE)


def has_cjk(text: str) -> bool:
    return any(0x4E00 <= ord(char) <= 0x9FFF for char in text)


def is_address_form(term: str) -> bool:
    """人物称谓（Richard先生/Helen夫人）只能按语境翻译，不能作为精确术语。"""
    t = term.strip()
    if not t or len(t) > 24:
        return False
    return any(t.endswith(suffix) and len(t) > len(suffix) for suffix in ADDRESS_SUFFIXES)


def is_generic_source(term: str) -> bool:
    """是否为不能独立强制译名的泛词。"""
    t = term.strip()
    if not t or len(t) <= 1:
        return True
    return normalize(t) in _GENERIC_NORMALIZED


def is_place_like(canonical: str, kind: str) -> bool:
    if kind in ("place", "location"):
        return True
    return any(canonical.endswith(suffix) for suffix in PLACE_SUFFIXES)


def is_descriptive_place(term: str, kind: str) -> bool:
    """纯描述性地点（如「城郊废弃酒庄地下室」）：场景标题可用，对白中随语境表达。"""
    t = term.strip()
    k = _ascii_lower(kind.strip())
    if not t or not has_cjk(t):
        return False
    place_like = k in ("place", "location") or any(
        t.endswith(suffix) for suffix in DESCRIPTIVE_PLACE_SUFFIXES
    )
    if not place_like:
        return False
    if t in EXACT_TITLE_TERMS or any(char.isascii() and char.isalpha() for char in t):
        return False
    if len(t) < 6:
        return False
    return any(marker in t for marker in DESCRIPTIVE_PLACE_MARKERS)


def _json_get(data: Any, key: str) -> Any:
    return data.get(key) if isinstance(data, dict) else None


def _json_str(data: Any, key: str) -> str:
    value = _json_get(data, key)
    return value if isinstance(value, str) else ""


def _json_str_list(data: Any, key: str) -> list[str]:
    value = _json_get(data, key)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def classify_term(canonical: str, data: dict[str, Any]) -> str:
    """推断术语类型；优先使用模型/人工写入的 term_kind。"""
    raw_kind = _json_get(data, "term_kind")
    kind = _ascii_lower(raw_kind.strip()) if isinstance(raw_kind, str) else ""
    if kind:
        return kind
    if canonical in EXACT_TITLE_TERMS:
        return "title"
    if is_generic_source(canonical):
        return "common_noun"
    if is_place_like(canonical, ""):
        return "place"
    if any(char.isascii() and char.isalpha() for char in canonical):
        return "proper_name"
    return "term"


def enforcement_for(canonical: str, data: dict[str, Any]) -> str:
    """术语执行策略：exact 精确强制 / lexical 词形参考 / contextual 情境参考。"""
    kind = classify_term(canonical, data)
    if is_generic_source(canonical) and canonical not in EXACT_TITLE_TERMS:
        return CONTEXTUAL
    if is_descriptive_place(canonical, kind):
        return CONTEXTUAL
    raw_declared = _json_get(data, "enforcement")
    declared = _ascii_lower(raw_declared.strip()) if isinstance(raw_declared, str) else ""
    if declared in (EXACT, LEXICAL, CONTEXTUAL):
        return declared
    if kind in ("proper_name", "proper_noun", "title", "place", "location", "item"):
        return EXACT
    if kind in ("common_noun", "species", "group", "concept"):
        return CONTEXTUAL
    if is_generic_source(canonical):
        return CONTEXTUAL
    # 旧数据没有 term_kind：保守兜底为情境参考
    return CONTEXTUAL


def _dedup_adjacent(items: list[str]) -> list[str]:
    # 参照用的是 Vec::dedup（只去相邻重复），不是全局去重
    result: list[str] = []
    for item in items:
        if not result or result[-1] != item:
            result.append(item)
    return result


def auto_variants(standard_en: str, declared: list[str]) -> list[str]:
    """补足常见合法词形（复数、所有格、家族/部族简称），避免合法变体被误判未命中。"""
    out = [value.strip() for value in declared if value.strip()]
    en = standard_en.strip()
    if not en or has_cjk(en):
        return _dedup_adjacent(out)
    words = en.split()
    last = words[-1]
    lower = last.lower()
    plural_last = IRREGULAR_PLURALS.get(lower)
    if plural_last is None:
        if lower.endswith(("s", "x", "z", "ch", "sh")):
            plural_last = f"{last}es"
        elif len(lower) > 1 and lower.endswith("y") and lower[-2] not in "aeiou":
            plural_last = f"{last[:-1]}ies"
        elif lower.endswith("f"):
            plural_last = f"{last[:-1]}ves"
        elif lower.endswith("fe"):
            plural_last = f"{last[:-2]}ves"
        else:
            plural_last = f"{last}s"
    out.append(" ".join([*words[:-1], plural_last]))
    out.append(f"{en}'s")
    # 家族/部族名称允许省略类别词；普通词组成的名称（Blood Clan）不缩成 Blood
    for suffix in (" Family", " Tribe", " Clan"):
        if en.endswith(suffix):
            core = en[: -len(suffix)].strip()
            if core and core.lower() not in ("blood", "pure", "royal"):
                out.append(core)
    out = _dedup_adjacent(out)
    return [value for value in out if value and value.lower() != en.lower()]


_WORD_PATTERN_CACHE: dict[tuple[str, bool], re.Pattern[str]] = {}


def _word_pattern_plain(word: str, ignore_case: bool) -> re.Pattern[str]:
    # 参照的 regex crate 不支持 look-around，边界只能在匹配后手工校验
    flags = "(?i)" if ignore_case else ""
    return re.compile(f"{flags}{re.escape(word)}")


def _word_pattern_cached(word: str, ignore_case: bool) -> re.Pattern[str]:
    key = (word, ignore_case)
    pattern = _WORD_PATTERN_CACHE.get(key)
    if pattern is None:
        pattern = _word_pattern_plain(word, ignore_case)
        _WORD_PATTERN_CACHE[key] = pattern
    return pattern


def _prev_char(text: str, index: int) -> str | None:
    return text[index - 1] if index > 0 else None


def _next_char(text: str, index: int) -> str | None:
    return text[index] if index < len(text) else None


def _word_bounded_at(text: str, start: int, end: int) -> bool:
    """英文词边界：位置前后不能是 ASCII 字母/数字（文本边界视为允许）。"""
    prev = _prev_char(text, start)
    nxt = _next_char(text, end)
    prev_blocked = prev is not None and prev.isascii() and prev.isalnum()
    next_blocked = nxt is not None and nxt.isascii() and nxt.isalnum()
    return not prev_blocked and not next_blocked


def _find_word_bounded(text: str, word: str, ignore_case: bool) -> list[tuple[int, int]]:
    return [
        (match.start(), match.end())
        for match in _word_pattern_cached(word, ignore_case).finditer(text)
        if _word_bounded_at(text, match.start(), match.end())
    ]


def target_hits_term(target_text: str, standard_en: str, variants: list[str]) -> str:
    """译文是否命中术语（标准译名或任一合法变体）。命中返回命中形态，未命中返回空串。"""
    candidates = [standard_en, *auto_variants(standard_en, variants)]
    for raw_candidate in candidates:
        candidate = raw_candidate.strip()
        if not candidate:
            continue
        if has_cjk(candidate):
            if normalize(candidate) in normalize(target_text):
                return candidate
        elif _find_word_bounded(target_text, candidate, True):
            return candidate
    return ""


def case_drifted(target_text: str, standard_en: str, variants: list[str]) -> bool:
    """casefold 命中但精确大小写不一致（wolf king vs Wolf King）→ True。"""
    if not target_hits_term(target_text, standard_en, variants):
        return False
    return not _find_word_bounded(target_text, standard_en, False)


@dataclass
class TermRecord:
    id: str
    canonical: str
    aliases: list[str]
    en: str
    variants: list[str]
    kind: str
    policy: str
    source_forms: list[str]
    forced_forms: list[str]
    merged_into: str | None = None


@dataclass
class SourceMatch:
    source_form: str
    canonical: str
    en: str
    variants: list[str]
    policy: str
    kind: str
    force: bool
    record_id: str


def _place_alias_compatible(canonical: str, alias: str) -> bool:
    """地点别名必须指向同类地点，避免「家族」被当作「庄园」的别名。"""
    c_suffix = next((suffix for suffix in PLACE_SUFFIXES if canonical.endswith(suffix)), None)
    a_suffix = next((suffix for suffix in PLACE_SUFFIXES if alias.endswith(suffix)), None)
    if c_suffix is None and a_suffix is None:
        return True
    if c_suffix is None or a_suffix is None:
        return False
    return a_suffix == c_suffix or canonical.endswith(alias) or alias.endswith(canonical)


def _clean_aliases(canonical: str, aliases: list[str]) -> list[str]:
    result: list[str] = []
    for raw in aliases:
        alias = raw.strip()
        if not alias or normalize(alias) == normalize(canonical):
            continue
        if is_generic_source(alias) or is_address_form(alias):
            continue
        if not _place_alias_compatible(canonical, alias):
            continue
        if alias not in result:
            result.append(alias)
    return result


def _same_named_entity(short: TermRecord, long: TermRecord) -> bool:
    """保守合并「正式全名 + 同后缀简称」的同一地点；绝不由裸泛词反向合并具体地点。"""
    if short.policy != EXACT or long.policy != EXACT:
        return False
    short_place_like = is_place_like(short.canonical, short.kind)
    long_place_like = is_place_like(long.canonical, long.kind)
    if not (short_place_like and long_place_like):
        return False
    if is_generic_source(short.canonical) or len(short.canonical) < 3:
        return False
    if not long.canonical.endswith(short.canonical):
        return False
    short_en = normalize(short.en)
    long_en = normalize(long.en)
    return bool(short_en) and bool(long_en) and (
        short_en == long_en or long_en.endswith(short_en)
    )


def _seq_ratio(a: str, b: str) -> float:
    """difflib.SequenceMatcher.ratio 的近似：2 * LCS / (len_a + len_b)。"""
    a_chars = list(a)
    b_chars = list(b)
    n = len(a_chars)
    m = len(b_chars)
    if n == 0 and m == 0:
        return 1.0
    if n == 0 or m == 0:
        return 0.0
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            if a_chars[i].lower() == b_chars[j].lower():
                dp[i][j] = dp[i + 1][j + 1] + 1
            else:
                dp[i][j] = max(dp[i + 1][j], dp[i][j + 1])
    return 2.0 * dp[0][0] / (n + m)


def build_term_records(entries: list[dict[str, Any]]) -> list[TermRecord]:
    """把 DB/上下文知识条目规整为可匹配的术语记录。"""
    records: list[TermRecord] = []
    for item in entries:
        if _json_get(item, "item_type") != "term":
            continue
        raw_canonical = _json_get(item, "canonical_key")
        canonical = raw_canonical.strip() if isinstance(raw_canonical, str) else ""
        raw_data = _json_get(item, "data")
        data = raw_data if isinstance(raw_data, dict) else {}
        en = _json_str(data, "translation").strip()
        if not canonical or is_address_form(canonical):
            continue
        kind = classify_term(canonical, data)
        policy = enforcement_for(canonical, data)
        raw_alias_values = _json_get(item, "aliases")
        raw_aliases = (
            [value for value in raw_alias_values if isinstance(value, str)]
            if isinstance(raw_alias_values, list)
            else []
        )
        aliases = _clean_aliases(canonical, raw_aliases)
        if not en:
            policy = CONTEXTUAL
        source_forms = [canonical, *aliases]
        # 地点/物件的别名是同一实体的名字，必须统一；人物称谓按语境翻译
        forced_forms = list(source_forms) if kind in ("place", "location", "item") else [canonical]
        raw_id = _json_get(item, "id")
        record_id = raw_id if isinstance(raw_id, str) else canonical
        records.append(
            TermRecord(
                id=record_id,
                canonical=canonical,
                aliases=aliases,
                en=en,
                variants=auto_variants(en, _json_str_list(data, "variants")),
                kind=kind,
                policy=policy,
                source_forms=source_forms,
                forced_forms=forced_forms,
                merged_into=None,
            )
        )

    # 子地点沿用地点的正式英文前缀，修复 legacy 数据的拼写漂移。
    # 参照在循环前克隆记录快照，避免后续迭代读到已修改的 en。
    exact: list[tuple[int, TermRecord]] = [
        (index, copy.deepcopy(record))
        for index, record in enumerate(records)
        if record.policy == EXACT and record.en
    ]
    for child_index, child in exact:
        for parent_index, parent in exact:
            if child_index == parent_index or not child.canonical.startswith(parent.canonical):
                continue
            if len(child.canonical) <= len(parent.canonical):
                continue
            parent_words = parent.en.split()
            child_words = child.en.split()
            if len(parent_words) > len(child_words):
                continue
            prefix = child_words[: len(parent_words)]
            similar = all(
                _seq_ratio(a.lower(), b.lower()) >= 0.86
                for a, b in zip(prefix, parent_words, strict=True)
            )
            if similar:
                new_en = " ".join([*parent_words, *child_words[len(parent_words) :]])
                records[child_index].variants = auto_variants(new_en, [])
                records[child_index].en = new_en

    # 同一地点的规范全名与简称合并：运行时统一用规范名，DB 条目保留可追溯
    exact_ids = [record.id for record in records if record.policy == EXACT]
    for short_id in exact_ids:
        short_index = next(index for index, record in enumerate(records) if record.id == short_id)
        if records[short_index].merged_into is not None:
            continue
        for long_id in exact_ids:
            if short_id == long_id:
                continue
            long_index = next(
                index for index, record in enumerate(records) if record.id == long_id
            )
            # short 必须是更短的那个
            if len(records[short_index].canonical) >= len(records[long_index].canonical):
                continue
            if not _same_named_entity(records[short_index], records[long_index]):
                continue
            records[short_index].merged_into = records[long_index].id
            forms = [records[short_index].canonical, *records[short_index].aliases]
            long_record = records[long_index]
            # 短名与长名合并后，两者都进入长记录的 source/forced 表
            forms = [form for form in forms if form not in long_record.source_forms]
            long_record.source_forms.extend(forms)
            for form in forms:
                if form not in long_record.forced_forms:
                    long_record.forced_forms.append(form)
            break
    return records


def _occurrences(text: str, form: str) -> list[tuple[int, int]]:
    """返回文本中某词形的所有出现位置（normalized 空间）。"""
    normalized_text = normalize(text)
    normalized_form = normalize(form)
    if not normalized_form:
        return []
    if has_cjk(form):
        result: list[tuple[int, int]] = []
        start = 0
        while True:
            index = normalized_text.find(normalized_form, start)
            if index == -1:
                break
            result.append((index, index + len(normalized_form)))
            # 参照跳过整个词形（不找重叠出现），推进长度至少为 1
            start = index + max(len(normalized_form), 1)
        return result
    return _find_word_bounded(normalized_text, normalized_form, True)


@dataclass
class _Candidate:
    start: int
    end: int
    form: str
    norm_form: str
    record: TermRecord


def select_source_matches(records: list[TermRecord], text: str) -> list[SourceMatch]:
    """从文本中选出应强制/参考的术语命中：最长词形优先、歧义丢弃、简称统一用规范名。"""
    active = [record for record in records if record.merged_into is None]
    candidates: list[_Candidate] = []
    for record in active:
        for form in record.source_forms:
            for start, end in _occurrences(text, form):
                candidates.append(_Candidate(start, end, form, normalize(form), record))
    if not candidates:
        return []

    # 同一位置的词形冲突：canonical 优先，其次同译名可合并，否则歧义丢弃
    by_span: dict[tuple[int, int], list[_Candidate]] = {}
    for candidate in candidates:
        by_span.setdefault((candidate.start, candidate.end), []).append(candidate)
    span_choice: list[_Candidate] = []
    for group in by_span.values():
        records_here: dict[str, TermRecord] = {}
        for candidate in group:
            records_here.setdefault(candidate.record.id, candidate.record)
        if len(records_here) == 1:
            span_choice.append(group[0])
            continue
        canonical_hits = [
            candidate
            for candidate in group
            if normalize(candidate.record.canonical) == candidate.norm_form
        ]
        if len(canonical_hits) == 1:
            span_choice.append(canonical_hits[0])
            continue
        ens = {normalize(candidate.record.en) for candidate in group if candidate.record.en}
        if len(ens) == 1:
            span_choice.append(group[0])
        # 其余视为歧义：不进入强制表

    # 最长词形优先；同长度按出现位置稳定排序
    span_choice.sort(key=lambda candidate: (-(candidate.end - candidate.start), candidate.start))
    chosen: list[SourceMatch] = []
    occupied: list[tuple[int, int]] = []
    seen_forms: set[str] = set()
    for candidate in span_choice:
        start, end = candidate.start, candidate.end
        if any(not (end <= a or start >= b) for a, b in occupied):
            continue
        occupied.append((start, end))
        if candidate.norm_form in seen_forms:
            continue
        seen_forms.add(candidate.norm_form)
        record = candidate.record
        forced = any(normalize(candidate.form) == normalize(form) for form in record.forced_forms)
        chosen.append(
            SourceMatch(
                source_form=candidate.form,
                canonical=record.canonical,
                en=record.en,
                variants=list(record.variants),
                policy=record.policy,
                kind=record.kind,
                force=forced,
                record_id=record.id,
            )
        )
    chosen.sort(key=lambda match: normalize(match.source_form))
    return chosen


def select_forced_specs_for_text(
    specs: dict[str, Any], text: str
) -> dict[str, Any]:
    """在指定段落内按最长词形选择强制术语，避免短词命中长专名内部。"""
    candidates: list[tuple[int, int, str]] = []
    for form in specs:
        for start, end in _occurrences(text, form):
            candidates.append((start, end, form))
    candidates.sort(key=lambda item: (-(item[1] - item[0]), item[0]))
    selected: list[tuple[int, int]] = []
    forms: list[str] = []
    for start, end, form in candidates:
        if any(not (end <= a or start >= b) for a, b in selected):
            continue
        selected.append((start, end))
        forms.append(form)
    return {form: specs[form] for form in forms if form in specs}


def forced_term_specs(records: list[TermRecord], text: str) -> dict[str, dict[str, Any]]:
    """需要精确执行的术语：{source_form: spec}。普通名词不会进入此表。"""
    matched = select_source_matches(records, text)
    specs: dict[str, dict[str, Any]] = {}
    for match in matched:
        if match.policy != EXACT or not match.en or not match.force:
            continue
        specs[match.source_form] = {
            "source_form": match.source_form,
            "canonical": match.canonical,
            "en": match.en,
            "variants": list(match.variants),
            "policy": match.policy,
            "kind": match.kind,
            "force": match.force,
            "record_id": match.record_id,
        }
    return specs


def canonicalize_exact_terms(text: str, specs: dict[str, Any]) -> str:
    """把专名译文的合法大小写写法统一为知识库规范写法。"""
    out = text
    seen: set[str] = set()
    for spec in specs.values():
        raw_en = _json_get(spec, "en")
        en = raw_en.strip() if isinstance(raw_en, str) else ""
        if not en or en in seen:
            continue
        seen.add(en)
        if has_cjk(en):
            continue
        # 边界敏感的全局替换，从后往前避免前面的替换让后面的 span 失效
        spans = _find_word_bounded(out, en, True)
        for start, end in reversed(spans):
            out = out[:start] + en + out[end:]
    return out


def build_speaker_map(entries: list[dict[str, Any]]) -> dict[str, str]:
    """角色中文名/别名 -> 英文正式名；冲突别名不参与锚点校验。"""
    canonical_map: dict[str, str] = {}
    alias_map: dict[str, set[str]] = {}
    for item in entries:
        if _json_get(item, "item_type") != "character":
            continue
        raw_canonical = _json_get(item, "canonical_key")
        canonical = raw_canonical.strip() if isinstance(raw_canonical, str) else ""
        raw_data = _json_get(item, "data")
        data = raw_data if isinstance(raw_data, dict) else {}
        en = _json_str(data, "translation").strip()
        if not en:
            en = canonical
        if not canonical or not en:
            continue
        canonical_map.setdefault(normalize(canonical), en)
        raw_alias_values = _json_get(item, "aliases")
        raw_aliases = (
            [value for value in raw_alias_values if isinstance(value, str)]
            if isinstance(raw_alias_values, list)
            else []
        )
        for raw_alias in raw_aliases:
            alias = raw_alias.strip()
            if not alias or len(alias) <= 1:
                continue
            if normalize(alias) in PRONOUN_ALIASES:
                continue
            alias_map.setdefault(normalize(alias), set()).add(en)
    mapping = canonical_map
    for form, names in alias_map.items():
        if form in mapping:
            continue
        if len(names) == 1:
            mapping[form] = next(iter(names))
        # 多角色共享的别名（如「大人」「小姐」）不参与身份校验
    return mapping


def expected_speakers(source_speaker: str, speaker_map: dict[str, str]) -> set[str]:
    """把原文说话人（支持 A/B、A、B 等组合）解析为预期英文名集合。"""
    raw = source_speaker.strip()
    if not raw:
        return set()
    parts = [part.strip() for part in re.split(r"[/、,&和]", raw)]
    parts = [part for part in parts if part]
    expected = {
        speaker_map[normalize(part)]
        for part in parts
        if normalize(part) in speaker_map
    }
    if not expected:
        key = normalize(raw)
        if key in speaker_map:
            expected.add(speaker_map[key])
    return expected


_VO_SUFFIX_RE = re.compile(r"\s*\((?:V\.?O\.?|O\.?S\.?|voice-over)\)\s*$", re.IGNORECASE)


def expected_speakers_with_vo_tolerance(
    source_speaker: str, speaker_map: dict[str, str]
) -> set[str]:
    """expected_speakers 的宽容版：VO/OS 变体的期望集合同时包含基础名。

    模型对 DrakeVO 段常输出 Drake（不带 (V.O.)），基础名也应视为命中；
    身份判错仍由「译文用了其他已知角色名」兜底。
    """
    expected = expected_speakers(source_speaker, speaker_map)
    expanded = set(expected)
    for name in expected:
        base = _VO_SUFFIX_RE.sub("", name).strip()
        if base and base != name:
            expanded.add(base)
    return expanded
