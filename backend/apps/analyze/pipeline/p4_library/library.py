"""P4 爆款库入库编排：show upsert + 卡片/钩子/情绪债抽取。

同一视频重复生成报告只更新已有 show 的 report 字段，并整体重建其从属行，
保证入库幂等；钩子与债务抽取沿用报告渲染的「无证据不入库」口径。
"""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from apps.analyze.models.card import Card
from apps.analyze.models.debt import Debt
from apps.analyze.models.hook import Hook
from apps.analyze.models.show import Show
from apps.analyze.models.template import Template
from apps.analyze.pipeline.p2_analyze.schemas import HOOK_CATEGORIES
from apps.analyze.pipeline.p3_render.render import (
    DEFAULT_REPORT_TEMPLATE,
    DEFAULT_TEMPLATE_VERSION,
    valid_evidence,
)
from apps.analyze.services.show_fts import sync_show_fts

_ACCOUNT_KEYS = ("author", "account", "uploader", "nickname", "unique_id")


def _as_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def ensure_default_template(db: Session) -> Template:
    """确保当前默认版本模板行存在；老库或空库首次入库时自动补默认渲染模板。"""

    template = db.execute(
        select(Template).where(Template.version == DEFAULT_TEMPLATE_VERSION)
    ).scalar_one_or_none()
    if template is None:
        template = Template(
            version=DEFAULT_TEMPLATE_VERSION,
            name="默认编剧报告模板",
            prompt_json=None,
            render_template=DEFAULT_REPORT_TEMPLATE,
        )
        db.add(template)
        db.flush()
    elif not (template.render_template or "").strip():
        template.render_template = DEFAULT_REPORT_TEMPLATE
        db.flush()
    return template


def _account(meta: dict) -> str | None:
    for key in _ACCOUNT_KEYS:
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _data_card(video) -> dict:
    # 项目报告传入 Project（无 meta_json/duration_s），统一按可选属性读取
    meta = getattr(video, "meta_json", None)
    meta = meta if isinstance(meta, dict) else {}
    data = dict(meta)
    data["title"] = str(getattr(video, "title", "") or meta.get("title") or "").strip()
    data["duration_s"] = getattr(video, "duration_s", None)
    data["account"] = _account(meta)
    return data


def _partial(cards: dict) -> bool:
    for layer in ("l4", "l3"):
        payload = cards.get(layer)
        if isinstance(payload, dict) and isinstance(payload.get("partial"), bool):
            return payload["partial"]
    return True


def _episode_payloads(cards: dict) -> list[dict]:
    l2 = cards.get("l2")
    if isinstance(l2, dict):
        return [l2]
    if isinstance(l2, list):
        return [item for item in l2 if isinstance(item, dict)]
    return []


def _arc_payloads(cards: dict) -> list[dict]:
    l3 = cards.get("l3")
    if isinstance(l3, dict):
        return [l3]
    if isinstance(l3, list):
        return [item for item in l3 if isinstance(item, dict)]
    return []


def _extract_cards(show_id: int, cards: dict) -> list[Card]:
    rows: list[Card] = []

    l1 = cards.get("l1")
    if isinstance(l1, dict):
        for index, item in enumerate(l1.get("cards") or []):
            if isinstance(item, dict):
                rows.append(
                    Card(show_id=show_id, layer="L1", card_index=index, data_json=item)
                )

    for layer, key in (("L2", "l2"), ("L3", "l3"), ("L4", "l4")):
        payload = cards.get(key)
        if isinstance(payload, dict):
            rows.append(Card(show_id=show_id, layer=layer, card_index=0, data_json=payload))
        elif isinstance(payload, list):
            for index, item in enumerate(payload):
                if isinstance(item, dict):
                    rows.append(
                        Card(
                            show_id=show_id,
                            layer=layer,
                            card_index=index,
                            data_json=item,
                        )
                    )
    return rows


def _extract_hooks(show_id: int, cards: dict) -> list[Hook]:
    """L2 EpisodeCard.ending_hook → hooks 行；缺证据的钩子不参与统计。"""

    hooks: list[Hook] = []
    for payload in _episode_payloads(cards):
        ep = _as_int(payload.get("ep")) or 1
        hook = payload.get("ending_hook")
        if not isinstance(hook, dict):
            continue
        category = hook.get("category")
        strength = _as_int(hook.get("strength"))
        if (
            category not in HOOK_CATEGORIES
            or strength is None
            or not 1 <= strength <= 5
            or not valid_evidence(hook.get("evidence"))
        ):
            continue
        hooks.append(
            Hook(show_id=show_id, ep=ep, category=category, strength=strength)
        )
    return hooks


def _extract_debts(show_id: int, cards: dict) -> list[Debt]:
    """L3 ArcCard.debts → debts 行；立债时间缺失的条目不入库。"""

    debts: list[Debt] = []
    for arc in _arc_payloads(cards):
        for item in arc.get("debts") or []:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            established = item.get("established_at")
            ep = _as_int(established.get("ep")) if isinstance(established, dict) else None
            t = _as_float(established.get("t")) if isinstance(established, dict) else None
            if not content or ep is None or ep < 1 or t is None or t < 0:
                continue

            witnesses = [
                str(name).strip()
                for name in item.get("witnesses") or []
                if str(name).strip()
            ]
            payoff = _as_int(item.get("expected_payoff_episode"))
            if payoff is not None and payoff < 1:
                payoff = None
            debts.append(
                Debt(
                    show_id=show_id,
                    content=content,
                    established_at=f"EP{ep} @ {t:g}s",
                    expected_payoff_episode=payoff,
                    witnesses_json=witnesses,
                )
            )
    return debts


def build_show(
    video,
    cards: dict,
    report: str,
    db: Session,
    *,
    project_id: int | None = None,
    task_id: int | None = None,
    commit: bool = True,
) -> Show:
    """把一次渲染结果写入爆款库，审核事务可统一提交报告与任务终态。"""

    cards = cards if isinstance(cards, dict) else {}
    meta = _data_card(video)
    if project_id is not None:
        # 项目没有单集 meta，按集卡里实际出现的集号回填总集数供详情页使用
        episodes = _episode_payloads(cards)
        ep_numbers = {
            ep for ep in (_as_int(item.get("ep")) for item in episodes) if ep is not None
        }
        meta["total_episodes"] = len(ep_numbers) if ep_numbers else len(episodes)
        meta["ep_count"] = meta["total_episodes"]
    partial = _partial(cards)
    template = ensure_default_template(db)
    fallback_title = "未命名项目" if project_id is not None else "未命名视频"
    title = (
        str(getattr(video, "title", "") or meta.get("title") or "").strip()
        or fallback_title
    )

    show = db.scalar(select(Show).where(Show.task_id == task_id)) if task_id is not None else None
    if show is None:
        show = Show(video_id=None if project_id is not None else video.id, task_id=task_id)
        db.add(show)
        db.flush()
    if task_id is not None:
        show.review_status = "approved"

    show.video_id = None if project_id is not None else video.id
    show.project_id = project_id
    show.title = title
    show.account = meta.get("account")
    show.meta_json = meta
    show.report_md = report
    show.report_json = {
        "cards": cards,
        "meta": meta,
        "partial": partial,
        "report_md": report,
    }
    show.partial = partial
    show.template_version = template.version

    # 重复生成时整体重建从属行，避免旧卡片/钩子残留造成重复统计。
    db.execute(delete(Card).where(Card.show_id == show.id))
    db.execute(delete(Hook).where(Hook.show_id == show.id))
    db.execute(delete(Debt).where(Debt.show_id == show.id))

    card_rows = _extract_cards(show.id, cards)
    hook_rows = _extract_hooks(show.id, cards)
    db.add_all(card_rows)
    db.add_all(hook_rows)
    db.add_all(_extract_debts(show.id, cards))
    # FTS 行随从属行整体重建，重发布时旧索引文本不会残留
    sync_show_fts(
        db,
        show.id,
        show.title,
        show.account or "",
        [str(hook.category or "") for hook in hook_rows],
        [card.data_json for card in card_rows],
    )
    if commit:
        db.commit()
    else:
        db.flush()
    return show
