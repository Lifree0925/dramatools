"""L2 集卡调用器。

有 L1 场景卡时以场景卡为证据；L1 跳过时按工作流文档 8.2 的实证降级：
以台词对话轮次为节拍边界，scene_refs 留空、时间戳取台词轮次。
"""

from __future__ import annotations

from apps.analyze.pipeline.p2_analyze._llm import chat_card
from apps.analyze.pipeline.p2_analyze.prompts import build_l2_messages
from apps.analyze.pipeline.p2_analyze.schemas import EpisodeCard


class L2InputError(RuntimeError):
    """既无场景卡也无台词时间轴，无法产出带证据的集卡。"""


def _subtitle_source(episode: dict) -> str:
    sources = episode.get("subtitle_sources") or []
    for candidate in ("cc", "ocr", "asr"):
        if candidate in sources:
            return candidate
    return "unknown"


def build_dialogue_timeline(episode: dict) -> list[dict]:
    """把场景内台词行展开为对话轮次，并按场景时长均分得到轮次时间戳。

    P1 的 episodes JSON 只保留场景级起止时间，没有逐句时间戳；这里做确定性
    均分仅用于降级节拍边界，精度低于 ASR 行级时间戳，报告中仍按台词级证据对待。
    """

    source = _subtitle_source(episode)
    turns: list[dict] = []
    for scene in episode.get("scenes") or []:
        if not isinstance(scene, dict):
            continue
        texts = [str(line).strip() for line in scene.get("subtitle") or [] if str(line).strip()]
        if not texts:
            continue
        try:
            start = float(scene.get("start") or 0.0)
            end = float(scene.get("end") or 0.0)
        except (TypeError, ValueError):
            continue
        if end < start:
            start, end = end, start
        span = end - start
        step = span / len(texts) if texts else 0.0
        for offset, text in enumerate(texts):
            if step > 0:
                turn_start = start + offset * step
                turn_end = start + (offset + 1) * step
            else:
                turn_start = turn_end = start
            turns.append(
                {
                    "turn": len(turns) + 1,
                    "scene_id": scene.get("id"),
                    "t": [round(turn_start, 3), round(turn_end, 3)],
                    "text": text,
                    "source": source,
                }
            )
    return turns


def run_l2(
    episode: dict,
    scene_cards: list,
    *,
    client,
    official_synopsis: str | None = None,
) -> EpisodeCard:
    """生成 L2 集卡；无场景卡时自动切到台词时间轴降级。"""

    timeline = build_dialogue_timeline(episode)
    if not scene_cards and not timeline:
        raise L2InputError("无场景卡且无台词时间轴，无法生成 L2 集卡")
    messages = build_l2_messages(
        episode,
        scene_cards,
        official_synopsis=official_synopsis,
        dialogue_timeline=timeline,
    )
    try:
        ep = int(episode.get("ep") or 1)
    except (TypeError, ValueError):
        ep = 1
    # L2 缺失会让 L3/L4 全部跳过，校验失败时值得再走一次修复专家
    return chat_card(
        client,
        messages,
        EpisodeCard,
        context=f"EP{ep} 集卡",
        auto_repair=True,
        reasoning_effort="high",
    )
