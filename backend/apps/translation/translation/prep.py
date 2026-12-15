"""翻译任务预生成：角色声音卡、章节剧情卡、术语候选。

一次 LLM 调用产出三类增强数据，全部落 knowledge_items：
- 角色声音卡 → character 条目的 personality/speech_style/emotional_range（auto_approved，
  立即参与窗口注入；用户在知识页可改）
- 章节剧情卡 → storyline 条目（auto_approved，防剧透按章注入）
- 术语候选 → term 条目（candidate，用户确认后参与术语锁定）

幂等：存在 source="prep" 的条目即跳过，用户删除后可重新生成。
失败降级：任何异常只记日志不阻塞翻译主流程（无增强数据时窗口照常翻译）。
"""

import logging
import re
from collections import Counter
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from apps.translation.models.translation_knowledge import KnowledgeItem
from apps.translation.models.translation_project import Chapter, SourceSegment
from apps.translation.translation.llm_adapter import TranslationChat
from apps.translation.translation.prompts import PREP_SYSTEM, STORYLINE_SYSTEM
from apps.translation.translation.translation import chat_json
from core.models.task import Task

logger = logging.getLogger(__name__)

PREP_SOURCE_TAG = "prep"
_SAMPLES_PER_SPEAKER = 10
# 剧情卡分批生成：小模型长输出会偷懒漏章，15 章一批保证逐章覆盖
_STORYLINE_BATCH = 15
# 候选直接交给模型判断专名/设定词，碎片由模型自行拒绝；
# 上限 80 保证真词在动作长句滑窗碎片中仍能进入候选列表。
_MAX_CANDIDATE_TERMS = 80
_MIN_TERM_FREQ = 3
# 预生成是增强数据而非正文翻译，独立用 60s 超时：不继承窗口翻译的 300s，
# 否则单次调用 ×3 重试会把任务启动拖到分钟级
PREP_LLM_TIMEOUT = 60.0

# 词频候选过滤：代词、常用动词与泛用副词不参与术语判断
_STOPWORDS = {
    "我们", "你们", "他们", "她们", "它们", "自己", "什么", "怎么", "为什么",
    "不是", "就是", "还是", "可以", "已经", "没有", "知道", "现在", "这里",
    "那里", "这个", "那个", "时候", "一个", "真的", "如果", "但是", "因为",
    "所以", "觉得", "告诉", "不过", "只是", "不会", "不能", "不要", "一点",
    "那么", "这样", "那样", "一样", "一定", "一直", "然后", "于是", "难道",
    "好像", "也许", "可能", "应该", "必须", "任何", "所有", "全部", "根本",
}
# 含虚字的 ngram 是句法碎片（「黑石古堡的」「的露娜」），不可能成为术语
_FUNCTION_CHARS = set("的了着在是就都被把从到对和与或但也却而又再及很都还只个么些这那其每更越")


class PrepCharacter(BaseModel):
    name: str
    translation: str = ""
    personality: str = ""
    speech_style: str = ""
    emotional_range: str = ""


class PrepStoryline(BaseModel):
    chapter_no: int
    summary: str = ""
    key_events: list[str] = Field(default_factory=list)
    prior_deps: list[str] = Field(default_factory=list)
    foreshadowing: list[str] = Field(default_factory=list)
    character_states: dict[str, str] = Field(default_factory=dict)


class PrepTerm(BaseModel):
    term: str
    en: str = ""
    kind: str = "other"


class PrepOutput(BaseModel):
    characters: list[PrepCharacter] = Field(default_factory=list)
    storylines: list[PrepStoryline] = Field(default_factory=list)
    terms: list[PrepTerm] = Field(default_factory=list)


class StorylineBatch(BaseModel):
    storylines: list[PrepStoryline] = Field(default_factory=list)


def _dialogue_body(line: str) -> str:
    """台词行去掉说话人与括号提示，只留正文供抽样与词频统计。"""
    match = re.match(r"^[^\s：:（）()【】\[.\]\"'’“”]{1,24}\s*(?:（[^）]{1,40}）)?[：:]\s*(.*)$", line)
    return match.group(1).strip() if match else line.strip()


def _front_matter_texts(db: Session, source_document_id: str) -> list[str]:
    """第一章之前的大纲/人物小传等前置资料（无章节归属的段）。"""
    rows = db.scalars(
        select(SourceSegment.source_text)
        .where(
            SourceSegment.source_document_id == source_document_id,
            SourceSegment.chapter_id.is_(None),
        )
        .order_by(SourceSegment.segment_no)
    ).all()
    return [text for text in rows if isinstance(text, str) and text.strip()]


def _sample_lines(db: Session, source_document_id: str) -> list[str]:
    """按说话人均匀抽样台词（每角色至多 _SAMPLES_PER_SPEAKER 条，覆盖全剧）。"""
    rows = db.execute(
        select(SourceSegment.speaker_name, SourceSegment.source_text)
        .where(
            SourceSegment.source_document_id == source_document_id,
            SourceSegment.segment_type == "dialogue",
            SourceSegment.speaker_name.is_not(None),
        )
        .order_by(SourceSegment.segment_no)
    ).all()
    grouped: dict[str, list[str]] = {}
    for speaker, text in rows:
        if not isinstance(speaker, str) or not speaker.strip():
            continue
        body = _dialogue_body(text or "")
        if body:
            grouped.setdefault(speaker.strip(), []).append(body)
    blocks: list[str] = []
    for speaker, lines in grouped.items():
        picked = lines
        if len(lines) > _SAMPLES_PER_SPEAKER:
            step = len(lines) / _SAMPLES_PER_SPEAKER
            picked = [lines[int(i * step)] for i in range(_SAMPLES_PER_SPEAKER)]
        quoted = "\n".join(f"- {line}" for line in picked)
        blocks.append(f"### {speaker}\n{quoted}")
    return blocks


def _chapters_list(db: Session, source_document_id: str) -> list[str]:
    rows = db.execute(
        select(Chapter.chapter_no, Chapter.title)
        .where(Chapter.source_document_id == source_document_id)
        .order_by(Chapter.chapter_no)
    ).all()
    return [
        f"{number}. {title}" if title else f"{number}."
        for number, title in rows
        if isinstance(number, int)
    ]


def _term_candidates(db: Session, source_document_id: str) -> list[str]:
    """机械提取高频中文词候选，交给模型判断专名/设定词。

    先按标点切分短片段，再对长片段滑 2-6 字窗口计数；被更长候选
    完全覆盖且频次不更高的碎片丢弃，避免「黑石古堡」被切成三个碎片。
    """
    rows = db.scalars(
        select(SourceSegment.source_text).where(
            SourceSegment.source_document_id == source_document_id,
            SourceSegment.segment_type.in_(("dialogue", "narrative")),
        )
    ).all()
    counter: Counter[str] = Counter()
    for text in rows:
        if not isinstance(text, str):
            continue
        for line in text.split("\n"):
            body = _dialogue_body(line)
            for chunk in re.split(r"[，。！？；：、\s…—·]+", body):
                # 只对纯中文段计数：英文名（Claire/Vincent）与 △ 标记不参与
                for run in re.findall(r"[一-龥]+", chunk):
                    if 2 <= len(run) <= 6:
                        if run not in _STOPWORDS and not any(
                            char in _FUNCTION_CHARS for char in run
                        ):
                            counter[run] += 1
                        continue
                    for size in range(2, 7):
                        for start in range(len(run) - size + 1):
                            ngram = run[start : start + size]
                            if ngram not in _STOPWORDS and not any(
                                char in _FUNCTION_CHARS for char in ngram
                            ):
                                counter[ngram] += 1
    kept: list[str] = []
    for word, count in counter.most_common():
        if count < _MIN_TERM_FREQ:
            break
        kept.append(word)
        if len(kept) >= _MAX_CANDIDATE_TERMS:
            break
    return kept


def build_prep_input(db: Session, source_document_id: str) -> str:
    """组装预生成输入：前置资料 + 抽样台词 + 章节列表 + 术语候选。"""
    blocks: list[str] = []
    front = _front_matter_texts(db, source_document_id)
    if front:
        blocks.append("[SOURCE OUTLINE]\n" + "\n".join(front[:60]))
    samples = _sample_lines(db, source_document_id)
    if samples:
        blocks.append("[CHARACTER LINE SAMPLES]\n" + "\n\n".join(samples))
    chapters = _chapters_list(db, source_document_id)
    if chapters:
        blocks.append("[CHAPTER LIST]\n" + "\n".join(chapters))
    candidates = _term_candidates(db, source_document_id)
    if candidates:
        blocks.append("[TERM CANDIDATES]\n" + "、".join(candidates))
    return "\n\n".join(blocks)


def has_prep_data(db: Session, project_id: str) -> bool:
    return (
        db.scalar(
            select(func.count())
            .select_from(KnowledgeItem)
            .where(KnowledgeItem.project_id == project_id, KnowledgeItem.source == PREP_SOURCE_TAG)
        )
        or 0
    ) > 0


def apply_prep_output(db: Session, project_id: str, output: PrepOutput) -> dict[str, int]:
    """把预生成结果落 knowledge_items；用户已确认（approved）的条目整体跳过。

    填缺字段方案会把未经用户确认的模型内容混进 approved 条目，仍属静默
    改写已确认知识，因此选择跳过：确认过的条目连 source 都不动。
    """
    report: dict[str, int] = {"voices": 0, "storylines": 0, "terms": 0}
    # 按 (item_type, canonical_key) 区分：角色名与术语共用中文名空间
    # （LLM 会把角色名当专名收进术语候选），必须分开匹配避免互相覆盖
    existing = {
        (item.item_type, item.canonical_key): item
        for item in db.scalars(
            select(KnowledgeItem).where(
                KnowledgeItem.project_id == project_id,
                KnowledgeItem.item_type.in_(("character", "storyline", "term")),
            )
        )
    }

    def upsert(canonical: str, item_type: str, status: str, data: dict[str, Any]) -> KnowledgeItem | None:
        item = existing.get((item_type, canonical))
        if item is not None and item.status == "approved":
            return None
        if item is None:
            item = KnowledgeItem(
                project_id=project_id,
                item_type=item_type,
                canonical_key=canonical,
                data_json={},
                status=status,
                source=PREP_SOURCE_TAG,
            )
            db.add(item)
            existing[(item_type, canonical)] = item
        merged = dict(item.data_json or {})
        for key, value in data.items():
            if value or key not in merged:
                merged[key] = value
        item.data_json = merged
        item.source = PREP_SOURCE_TAG
        item.status = status
        return item

    for character in output.characters:
        name = character.name.strip()
        if not name:
            continue
        if (
            upsert(
                name,
                "character",
                "auto_approved",
                {
                    "translation": character.translation.strip(),
                    "personality": character.personality.strip(),
                    "speech_style": character.speech_style.strip(),
                    "emotional_range": character.emotional_range.strip(),
                },
            )
            is not None
        ):
            report["voices"] += 1

    for storyline in output.storylines:
        if not isinstance(storyline.chapter_no, int):
            continue
        if (
            upsert(
                f"第{storyline.chapter_no}集",
                "storyline",
                "auto_approved",
                {
                    "chapter_no": storyline.chapter_no,
                    "summary": storyline.summary.strip(),
                    "key_events": [event for event in storyline.key_events if event.strip()],
                    "prior_deps": [dep for dep in storyline.prior_deps if dep.strip()],
                    "foreshadowing": [hint for hint in storyline.foreshadowing if hint.strip()],
                    "character_states": {
                        name: state
                        for name, state in storyline.character_states.items()
                        if state.strip()
                    },
                },
            )
            is not None
        ):
            report["storylines"] += 1

    seen_terms = {item.canonical_key for item in existing.values() if item.item_type == "term"}
    for term in output.terms:
        canonical = term.term.strip()
        if not canonical or canonical in seen_terms:
            continue
        seen_terms.add(canonical)
        # 消费方（build_term_records/classify_term/term_lock）只读
        # translation/term_kind 键；写 en/kind 会让模型建议被全链路静默丢弃，
        # 用户确认后还要再花一次 LLM 定名
        upsert(
            canonical,
            "term",
            "candidate",
            {"translation": term.en.strip(), "term_kind": term.kind.strip() or "other"},
        )
        report["terms"] += 1

    db.commit()
    return report


def run_prep(
    db: Session,
    project_id: str,
    source_document_id: str,
    chat: TranslationChat,
    model: str,
    check_running: Callable[[], None] | None = None,
    task_id: int | None = None,
) -> dict[str, Any]:
    """任务预生成入口：幂等；主调用失败抛异常由调用方降级处理。

    check_running 在剧情卡批间调用：取消任务时抛异常中断 prep，
    不让同步的批循环继续占住任务进度。task_id 提供时每批前刷新
    Task.updated_at（心跳），避免长批期间前端误判「响应较慢」。
    """
    if has_prep_data(db, project_id):
        return {"skipped": True}
    user = build_prep_input(db, source_document_id)
    if not user.strip():
        return {"skipped": True, "reason": "no source material"}
    output = chat_json(
        chat,
        model,
        PREP_SYSTEM,
        user,
        PrepOutput,
        "disabled",
        None,
        None,
        "prep",
        None,
        timeout=PREP_LLM_TIMEOUT,
    )
    # 主线调用的 storyline 输出不采用：主线输入含全剧跨章台词抽样，模型
    # 写第 N 章剧情卡时看得到后文章节台词，防剧透只剩 prompt 指令。
    # 剧情卡全部走分批路径（只给章节标题 + 大纲），生成输入先与跨章台词解耦。
    # 声音卡与术语候选先落库（独立 commit）：剧情卡批失败只丢剧情卡，
    # 不再整体抛异常把主调用产出一起丢弃。
    report = apply_prep_output(
        db,
        project_id,
        PrepOutput(characters=output.characters, terms=output.terms),
    )

    # 剧情卡分批补全：小模型一次性输出全部章节会漏章，15 章一批逐批生成
    chapter_titles = _chapters_list(db, source_document_id)
    front = _front_matter_texts(db, source_document_id)
    outline_block = "[SOURCE OUTLINE]\n" + "\n".join(front[:60]) if front else ""
    storylines: list[PrepStoryline] = []
    covered: set[int] = set()
    for start in range(0, len(chapter_titles), _STORYLINE_BATCH):
        if check_running is not None:
            check_running()
        if task_id is not None:
            # 心跳：长批生成期间每批刷新 updated_at，前端据此判定任务活跃
            try:
                db.execute(
                    update(Task).where(Task.id == task_id).values(updated_at=func.now())
                )
                db.commit()
            except Exception:
                db.rollback()
                logger.warning("任务 %s prep 批间心跳刷新失败", task_id, exc_info=True)
        batch_titles = chapter_titles[start : start + _STORYLINE_BATCH]
        pending = [
            title
            for title in batch_titles
            if _chapter_no_of(title) not in covered
        ]
        if not pending:
            continue
        batch_input = "\n\n".join(
            block
            for block in (
                outline_block,
                "[CHAPTER TITLES]\n" + "\n".join(pending),
            )
            if block
        )
        try:
            batch = chat_json(
                chat,
                model,
                STORYLINE_SYSTEM,
                batch_input,
                StorylineBatch,
                "disabled",
                None,
                None,
                "prep_storyline",
                None,
                timeout=PREP_LLM_TIMEOUT,
            )
        except Exception as exc:  # noqa: BLE001 - 批失败只丢该批，主调用产出已落库
            logger.warning(
                "任务预生成剧情卡第 %s 批失败，跳过该批：%s",
                start // _STORYLINE_BATCH + 1,
                exc,
            )
            continue
        for storyline in batch.storylines:
            if storyline.chapter_no not in covered:
                storylines.append(storyline)
                covered.add(storyline.chapter_no)
    if storylines:
        report["storylines"] = apply_prep_output(
            db, project_id, PrepOutput(storylines=storylines)
        )["storylines"]
    report["skipped"] = False
    return report


def _chapter_no_of(title: str) -> int:
    match = re.match(r"^(\d+)[.]", title)
    return int(match.group(1)) if match else -1
