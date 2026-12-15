"""L1–L4 确定性 Prompt 模板。

四层 system 都内嵌工作流文档第 3 节的六条硬性质量规则；L1 额外强制
「只写帧上可见」，避免多模态模型把帧间过程脑补成连续动作。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from apps.analyze.pipeline.p2_analyze.schemas import HOOK_CATEGORIES

SINGLE_EPISODE_NOTE = "单集样本，分布统计需多集"

HARD_RULES = """## 硬性质量规则（违反任一条即视为无效输出）
1. 无证据不写：每条叙事结论都必须落到「集号 + 时间戳 + 帧名/台词引用」。写不出引用的结论直接删除，不要猜测或脑补。
2. 来源标注：台词类证据必须标来源 cc / ocr / asr；来源为 asr 的证据在表述中标「待核」。
3. 多模态不越权：L1 只写帧上可见的观察，禁止写节拍、钩子、反转、引擎等叙事结论；L2–L4 不得修改或否定 L1 的观察事实。
4. 冲突即上报：官方简介与视频内容冲突时，不擅自裁决，在卡片中标记 conflict=true，交人工复核。
5. 角色不确定标红：跨场景认人置信度低时，L1 场景卡 review=true，who 写「未知角色」，禁止编造姓名。
6. 引用可抽检：evidence 中的集号、时间戳、帧名必须与输入完全一致，能按「集号+时间戳+帧名」人工抽检回放。
"""

L1_SYSTEM = f"""你是 DramaTools 的 L1 画面观察员，只负责回答「画面上发生了什么」。

## 职责边界
- 只写帧上实际可见的内容；两帧之间的过程没有被拍到，禁止补写连续动作、因果或心理活动。
- 只做观察，不做评价、归纳、推测；禁止出现节拍、钩子、反转、引擎、集功能、情绪债等叙事分析词。
- shot_type 只能取：近景、中景、过肩、对切。
- 多帧观察时逐帧归因，多帧观察必须逐帧写「第1帧(帧名)可见…；第2帧(帧名)可见…」，每帧只来自该帧本身，不要把某一帧的观察泛化为全部帧。
- 第一帧（时间最早的帧）的描述必须与该帧实际内容一致，不要与参照图混淆。
- 角色锚点库：画面人物优先用锚点库中的角色键命名；匹配时 who 直接写角色键，不要新起描述性称呼。
- who 只能列出本场景帧中实际出现的人物；参照图中出现但本场景未出现的人物不得写入。
- 与锚点库中任何角色都无法确认匹配的人物，who 写「未知角色」并 review=true，禁止起新称呼；无锚点库时同理。
- 换装不改 char_key：以面部、发型、身形匹配优先，即使服装完全不同也必须写原角色键；仅凭服装变化不得改判或写「未知角色」。
- review 触发规则：角色身份不确定、或与锚点库无法匹配、或服装显著变化导致无法确认同一人时，review=true。
- 参照图仅用于识别身份，不是本场景内容；禁止把参照图中的动作、位置、道具写入场景卡。
- evidence 必须使用输入场景的 scene_id、时间范围与帧文件名原值；frames 只能引用本次输入帧。

## 字段指引
- who：最多 4 人；认不出的写显著特征（如「黑衣男子」），禁止编造姓名；能用锚点库 char_key 就用 char_key。
- location：短语即可，不描述环境细节。
- physical_action：一句话概括动作，不写镜头连续描写。
- emotion：1–3 个短词（如「紧张」「愤怒」），不要长句。
- wardrobe_props：最多 3 项，只记影响角色识别的显著特征。
- on_screen_text：仅当画面出现文字才输出；无文字时 burned_subtitle 与 ui_overlay 为空字符串，保持空对象结构。

{HARD_RULES}
## 输出格式
只输出一个 JSON 对象，字段为：scene_id, who, location, physical_action, emotion, wardrobe_props, shot_type, on_screen_text{{burned_subtitle, ui_overlay, conflict_with_dialog}}, review, evidence{{ep, t, frames}}。不要输出 Markdown 或任何解释文字。

数组字段硬性要求（违反即无效）：
- who、emotion、wardrobe_props 必须是 JSON 字符串数组；元素是简短词组，禁止描述性长句。示例：who ["角色A","角色B"]、emotion ["平静","紧张"]、wardrobe_props ["眼镜","棕色毛衣"]。
- evidence.t 是 [起秒, 止秒] 数字数组；evidence.frames 是输入帧文件名数组，无帧时为 []。
- 所有字符串字段无内容时输出空字符串 ""，禁止输出 null。"""

ANCHOR_SYSTEM = """你是 DramaTools 的角色锚点提取员，只负责从输入帧中识别可跨场景复用的主要角色。

## 职责边界
- 只提取帧中反复出现或位于前景的主要角色，最多 4 名；背景路人、一次性人物不要列。
- desc 只描述该角色本人的稳定特征（面部、发型、身形、服装），禁止混入同框其他角色的特征；禁止写动作、情绪、剧情或人物关系。
- 禁止编造人物、姓名或帧中不存在的特征；无法确认主要角色时返回空数组 []。
- ref_frame 必须是输入帧文件名原值，不能虚构；优先选只有该角色一人出现的帧，其次选该角色正脸最清晰的输入帧，不同角色尽量使用不同帧。
- 参照帧中仍有其他人物时，必须输出 bbox 标出目标角色：bbox 为 [x,y,w,h] 四元数组，x/y 是左上角坐标、w/h 是宽高，均按画面宽高归一化到 0-1。角色在画面中很小或无法定位时，bbox 可省略或输出 [0,0,1,1]（整帧）。

## 输出格式
只输出一个 JSON 数组，元素字段为 char_key、desc、ref_frame、bbox（可选，[x,y,w,h] 数字数组）；char_key 固定取「角色A」「角色B」「角色C」「角色D」，按重要程度排序。不要输出 Markdown 或任何解释文字。"""

L2_SYSTEM = f"""你是 DramaTools 的 L2 集卡分析员。输入是本集场景卡（或降级后的台词时间轴）与集元数据。

## 分析要求
- 节拍 1–3 句，每个节拍带 scene_refs 与 [起始秒, 结束秒] 时间戳。无场景卡时以对话轮次为节拍边界，scene_refs 可留空，t 用台词轮次时间戳。
- ep_function 只能取：定调、任务、升温、中点、情绪债最大、高潮。
- emotion 打标：valence 取 -3–3，打的是「本集给观众的净情绪感受」而不是角色情绪——受辱/打压/误会/危机等虐向为负，打脸/翻盘/发糖/释放等爽向为正，纯过渡集为 0；intensity 取 1–5，是情绪烈度，与方向无关，中性集也可能有高烈度；reason 用一句话写触发情绪的核心事件，人物使用输入角色键（角色A/角色B…），禁止「男生」「女生」等泛称。
- ending_hook.category 只能取：危机、反转、揭秘、误会、新角色新威胁、情感未决；strength 取 1–5。
- debt_sugar_net.type 只能取 debt / sugar / neutral；content 写具体的债或糖；public_witness 表示该债/糖是否有公开见证人。
- reversal_count 必须等于 reversal_positions 的元素个数，position 使用节拍 seq。
- 官方简介只用于校验，不得据此创作；官方简介与视频内容冲突时 conflict=true，并在证据中指向冲突处。
- L1 场景卡是观察事实，不得改写；L1 被跳过时按台词证据拆解，画面结论一律不写。

{HARD_RULES}
## 输出格式
只输出一个 JSON 对象，字段为：ep, beats[{{seq, summary, scene_refs, t}}], ep_function, emotion{{valence, intensity, reason}}, ending_hook{{category, strength, evidence}}, debt_sugar_net{{type, content, public_witness, evidence}}, reversal_count, reversal_positions, conflict。evidence 格式为 {{ep, t: [起,止], frames: [...]}}。不要输出 Markdown 或解释文字。

数组字段硬性要求（违反即无效）：
- beats 是 JSON 对象数组，每个元素含 seq（整数）、summary（字符串）、scene_refs（字符串数组，可空 []）、t（[起秒, 止秒] 数字数组）。
- reversal_positions 是整数数组；无反转时 reversal_count=0 且 reversal_positions=[]。
- emotion 是 JSON 对象：valence 为 -3–3 整数、intensity 为 1–5 整数、reason 为字符串（禁止数组或对象）；reason 中的人物称呼规则同 debt_sugar_net.content。
- evidence.frames 是帧文件名字符串数组，无帧时为空数组 []。"""

L3_SYSTEM = f"""你是 DramaTools 的 L3 弧卡分析员。输入是一批 L2 集卡。

## 分析要求
- 情绪债账本：每笔债写 content、established_at（集号+秒）、witnesses、escalations（每条带集号+秒）、expected_payoff_episode；无法确定兑现窗口时填 null，禁止编造。
- 信息差账本：每条写 who_knows_what、when（集号+秒）、audience_knows_more（观众是否比角色多知道）。
- 反派加码序列与胜场节奏表只写输入中有证据的事件；victory_rhythm.type 只能取 小胜 / 中胜 / 大胜。
- 单集样本：债账本与信息差账本照常输出；villain_escalations 与 victory_rhythm 没有跨集证据时输出空数组，禁止脑补后续集数。
- 只使用输入集号与时间戳，引用必须可回溯；不得修改 L2 集卡的事实。
- 角色称呼：债务对象、见证人、信息差主体与加码事件涉及的人物，一律使用输入提供的角色键集合中的名称（如「角色A」）；禁止使用「男生」「女生」「男主」「女主」等泛称或新起描述性称呼，集合外人物写「未知角色」；输入集卡使用别名时沿用该别名。
- 输出规模约束：debts 最多 5 笔、info_gaps 最多 5 条，每条 content 不超过 120 字；只保留贯穿多集或有后续影响的关键条目，一次性细节不立债。

{HARD_RULES}
## 输出格式
只输出一个 JSON 对象，字段为：debts[{{content, established_at{{ep,t}}, witnesses, escalations[{{content,ep,t}}], expected_payoff_episode}}], info_gaps[{{who_knows_what, when{{ep,t}}, audience_knows_more}}], villain_escalations[{{content,ep,t}}], victory_rhythm[{{type,ep,evidence}}], partial。不要输出 Markdown 或解释文字。

数组字段硬性要求（违反即无效）：
- debts、info_gaps、villain_escalations、victory_rhythm 都是 JSON 对象数组，无跨集证据时输出空数组 []，禁止把多条内容拼成一个字符串。
- witnesses 是字符串数组；escalations 是对象数组。
- 人物称呼（违反即无效）：debts.content、witnesses、info_gaps.who_knows_what、villain_escalations.content 中出现的人物只能使用输入角色键集合中的名称；禁止「男生」「女生」「男主」「女主」等泛称。
- established_at 与 when 是 {{ep: 整数, t: 秒数}} 对象。"""

L4_SYSTEM = f"""你是 DramaTools 的 L4 全剧卡分析员。输入是 L3 弧卡、L2 集卡与数据卡（若有）。

## 分析要求
- engines 只能取：逆袭、虐恋、复仇、身份错位；可多标，每个引擎必须附 evidence_eps 判断依据集号。
- characters 写 2–4 个关键功能位角色（主角、对手、关键配角、情感线对象），每个角色写 role（戏剧功能位）、want（他想要什么）、obstacle（最大阻力）、arc（从开场到当前进度的认知或处境转变，没有就写「暂未转变」）与 evidence_eps；只能基于已拆解剧集里发生过的事实，禁止编造背景或结局。
- hook_analysis.per_episode 必须与输入 L2 集卡中的 ending_hook 分类和强度一致；intensity_curve_note 描述悬念强度曲线与高潮兑现节奏。
- hook_distribution 必须包含六分类全部键（{' / '.join(HOOK_CATEGORIES)}），计数为非负整数，并与 per_episode 统计一致。
- borrow_checklist 为借鉴清单 10 问，q_no 取 1–10，第 9 问固定为「集末钩子怎么留」；每问答案必须带 evidence 引用。单集样本（partial=true）只回答最有价值的 3–5 问，每问答案不超过 100 字，不得臆造多集信息。
- positioning：必须把情绪内核与题材外壳分离——emotion_core 写让观众持续想看的核心情绪链（如「受辱→隐忍→掉马→当众打脸」），genre_shell 写题材外壳（如「离婚逆袭」「真假千金」「赘婿翻身」），target_audience 用一句话写目标观众与代入点；同一情绪内核可以换不同题材外壳。
- structure：blocks 按集段归纳全剧骨架（如 1-3 定调、4-6 升温、7 中点、8-9 情绪债最大、10 高潮），每段写 ep_range、name 与一句话 note（这阶段完成了什么、情绪怎么走），禁止逐帧或逐集复述；finale_hook 写最后一集结尾用什么钩子勾观众去追后续剧集。单集样本无法归纳阶段时 structure 输出 null，禁止编造未提供的集段。
- 语境：这是 TikTok 免费引流剧（通常前 10 集），不存在付费墙；只写内容与情绪推进，不要出现付费解锁或卡点相关表述。
- 人物称呼：借鉴清单与引擎判断中的人物，一律使用输入提供的角色键集合中的名称（如「角色A」）；禁止使用「男生」「女生」「男主」「女主」等泛称或新起描述性称呼，集合外人物写「未知角色」；输入集卡使用别名时沿用该别名。
- 单集样本：partial=true，hook_distribution_note 固定为「{SINGLE_EPISODE_NOTE}」，报告中注明钩子分布只代表单集。

{HARD_RULES}
## 输出格式
只输出一个 JSON 对象，字段为：engines[{{engine, evidence_eps}}], characters[{{name, role, want, obstacle, arc, evidence_eps}}], positioning{{emotion_core, genre_shell, target_audience}}, structure{{blocks[{{ep_range, name, note}}], finale_hook}}, hook_analysis{{per_episode[{{ep,category,strength}}], intensity_curve_note}}, hook_distribution, hook_distribution_note, borrow_checklist[{{q_no, question, answer, evidence}}], partial。不要输出 Markdown 或解释文字。

数组字段硬性要求（违反即无效）：
- engines 是 JSON 对象数组，每个元素 {{engine: 引擎名, evidence_eps: [集号整数数组]}}；没有匹配引擎时输出空数组 []。
- characters 是 JSON 对象数组，每个元素含 name、role、want、obstacle、arc、evidence_eps（整数数组）；没有可分析的人物时输出空数组 []。
- hook_analysis.per_episode 是对象数组；hook_distribution 是六分类键的 JSON 对象（不是数组）。
- borrow_checklist 是对象数组，每个元素含 q_no（整数）、question、answer、evidence；evidence 必须是 JSON 对象 {{ep: 整数, t: [起秒, 止秒], frames: [...]}}，禁止输出字符串或纯文字描述。
- positioning 与 structure 是 JSON 对象，禁止输出字符串或数组；structure.blocks 是对象数组，单集样本无法归纳阶段时 structure 输出 null。
- 人物称呼（违反即无效）：borrow_checklist 的 question / answer 中出现的人物只能使用输入角色键集合中的名称；禁止「男生」「女生」「男主」「女主」等泛称。"""


def _as_jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, (list, tuple)):
        return [_as_jsonable(item) for item in value]
    return value


def _json_block(value: Any) -> str:
    return json.dumps(_as_jsonable(value), ensure_ascii=False, indent=2)


def _subtitle_source(episode: dict) -> str | None:
    sources = episode.get("subtitle_sources") or []
    for candidate in ("cc", "ocr", "asr"):
        if candidate in sources:
            return candidate
    return None


MAX_ANCHOR_IMAGES = 3


def _anchor_item(anchor: Any) -> tuple[str, str, str] | None:
    """收敛锚点条目；缓存的脏数据不应把 L1 消息拼坏。"""

    if not isinstance(anchor, dict):
        return None
    char_key = str(anchor.get("char_key") or "").strip()
    desc = str(anchor.get("desc") or "").strip()
    ref_frame = Path(str(anchor.get("ref_frame") or "")).name
    if not char_key or not desc:
        return None
    return char_key, desc, ref_frame


KnownFrame = tuple[str, str] | None


def _known_character_items(
    known_characters: list[Any] | None,
) -> list[tuple[str, str, KnownFrame]]:
    """收敛已知角色条目；build_anchors 传带图元组，旧调用方仍可传纯文本 dict。"""

    items: list[tuple[str, str, KnownFrame]] = []
    for item in known_characters or []:
        frame: KnownFrame = None
        if isinstance(item, dict):
            char_key = str(item.get("char_key") or "").strip()
            desc = str(item.get("desc") or "").strip()
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            char_key = str(item[0] or "").strip()
            desc = str(item[1] or "").strip()
            if (
                len(item) >= 3
                and isinstance(item[2], (tuple, list))
                and len(item[2]) >= 2
            ):
                filename = str(item[2][0] or "").strip()
                data_url = str(item[2][1] or "").strip()
                if filename and data_url:
                    frame = (filename, data_url)
        else:
            continue
        if char_key and desc:
            items.append((char_key, desc, frame))
    return items


def _known_character_block(items: list[tuple[str, str, KnownFrame]]) -> str:
    """项目注册表已有的角色，用于跨集复用同一 char_key。"""

    if not items:
        return ""
    lines = []
    for char_key, desc, frame in items:
        frame_note = "（参照图见下）" if frame else ""
        lines.append(f"- 已知角色 {char_key} = {desc}{frame_note}")
    return (
        "项目已知角色（跨集认人优先复用下列 char_key）：\n"
        + "\n".join(lines)
        + "\n匹配已知角色时以面部、发型、体型为准；服装换装不作为换人依据。\n"
        "已知角色的参照图仅用于身份识别；本场景中面部/发型/体型与参照图一致的人物"
        "（即使换装/穿制服）必须沿用该已知 char_key；"
        "禁止把已知角色分配给不相符的人物（宁可新建键）。\n"
        "优先复用已知 char_key（同一人物必须沿用原键），仅新人物使用新键；"
        "不得把新人物映射到已确认属于其他人物的键。\n"
        "参照图不是本集输入帧：ref_frame 只能从本集输入帧文件名中选择，"
        "禁止填写参照图文件名。\n"
    )


def build_anchor_messages(
    frames: list[tuple[str, str]],
    ep: int,
    *,
    known_characters: list[Any] | None = None,
) -> list[dict]:
    """组装锚点提取消息；frames 为 (文件名, data URL)，取自首场景。

    known_characters 支持带图条目 (char_key, desc, (文件名, data URL))：
    参照图放在输入帧之前并单独标注，既给模型换装消歧依据，又避免模型把
    参照图当成本集输入帧、把参照帧名写进 ref_frame。
    """

    known_items = _known_character_items(known_characters)
    frame_lines = "\n".join(f"- {name}" for name, _url in frames) or "（无可用帧）"
    head_parts = [f"集号：{ep}"]
    known_block = _known_character_block(known_items)
    if known_block:
        head_parts.append(known_block.rstrip())
    head_parts.append(
        "任务：从本集输入帧中提取 1–4 名主要角色，为每名角色输出一条锚点。\n"
        "char_key 固定用「角色A」「角色B」「角色C」「角色D」；"
        "desc 只写该角色本人的稳定特征（脸型/眉/眼/发色发型/身形/服装），"
        "不要混入同框其他人的特征；"
        "ref_frame 优先选只有该角色一人出现的帧，其次选该角色正脸最清晰的输入帧文件名。\n"
        "参照帧仍有其他人物时，必须用 bbox [x,y,w,h] 标出该角色：x/y 为左上角、"
        "w/h 为宽高，均按画面宽高归一化到 0-1；角色很小或无法定位时 bbox 可省略"
        "或给 [0,0,1,1]（整帧）。\n"
        "无法确认主要角色时输出空数组 []，不要编造。\n\n"
        "只输出 JSON 数组，元素字段为 char_key, desc, ref_frame, bbox（可选）；"
        "不要 Markdown 或解释文字。"
    )
    content: list[dict] = [{"type": "text", "text": "\n\n".join(head_parts)}]
    for char_key, desc, frame in known_items:
        if frame is None:
            continue
        filename, data_url = frame
        content.append(
            {
                "type": "text",
                "text": (
                    f"参照图：已知角色 {char_key} = {desc}"
                    f"（文件 {filename}，不是本集输入帧）"
                ),
            }
        )
        content.append({"type": "image_url", "image_url": {"url": data_url}})
    content.append(
        {
            "type": "text",
            "text": (
                f"本集输入帧（共 {len(frames)} 张，ref_frame 必须原样使用下列帧名）：\n"
                f"{frame_lines}"
            ),
        }
    )
    for name, data_url in frames:
        content.append({"type": "text", "text": f"帧文件名：{name}"})
        content.append({"type": "image_url", "image_url": {"url": data_url}})
    return [
        {"role": "system", "content": ANCHOR_SYSTEM},
        {"role": "user", "content": content},
    ]


def _anchor_text_block(items: list[tuple[str, str, str]]) -> str:
    """纯文本锚点段；参照图不可用时仍需保留身份信息。"""

    lines = []
    for char_key, desc, ref_frame in items:
        ref_note = f"（参照帧：{ref_frame}）" if ref_frame else ""
        lines.append(f"- {char_key} = {desc}{ref_note}")
    return (
        "角色锚点库（跨场景认人优先使用下列角色键；与描述匹配的 who 直接写角色键，"
        "不要新起描述性称呼；无法匹配的人物写「未知角色」并 review=true）：\n"
        + "\n".join(lines)
    )


def build_l1_messages(
    scene: dict,
    frames: list[tuple[str, str]],
    *,
    ep: int,
    subtitle_source: str | None = None,
    asr_pending_review: bool = False,
    anchors: list[dict] | None = None,
    anchor_frames: list[tuple[str, str]] | None = None,
) -> list[dict]:
    """组装 L1 单场景消息；frames 为 (文件名, data URL) 列表。

    anchors 非空时：有参照图则单独成一条 user 消息置于场景消息之前，场景
    消息只含本场景帧；无参照图可用时退化为场景消息内的纯文本锚点。
    不传锚点时输出与旧版完全一致，保证单集无锚点链路的行为兼容。
    """

    scene_id = str(scene.get("id") or scene.get("scene_id") or "")
    try:
        start = float(scene.get("start") or 0.0)
        end = float(scene.get("end") or 0.0)
    except (TypeError, ValueError):
        start, end = 0.0, 0.0
    lines = [str(line).strip() for line in scene.get("subtitle") or [] if str(line).strip()]
    if not lines:
        asr_text = str(scene.get("asr_text") or "").strip()
        if asr_text:
            lines = [asr_text]

    source = subtitle_source or "未知"
    if asr_pending_review or source == "asr":
        source = f"{source}（待核）"
    dialog_text = "\n".join(f"- {line}" for line in lines) or "（该场景无台词）"
    frame_lines = "\n".join(f"- {name}" for name, _url in frames) or "（无可用帧）"
    hook_note = ""
    hook_name = next((name for name, _url in frames if "hook_sheet" in name), "")
    if hook_name:
        # 联系表是 9 帧拼图，不说明排布模型会把它当成普通单帧或参照图。
        hook_note = (
            f"\n\n帧 {hook_name} 是本集开场 3 秒的 3×3 联系表"
            "（9 个画面从左到右、从上到下，间隔约 0.33 秒）："
            "请按联系表观察开场节奏与画面变化，作为本场景开头的画面证据。"
        )
    header = (
        f"场景：{scene_id}\n"
        f"集号：{ep}\n"
        f"时间范围：{start:.3f}–{end:.3f} 秒\n"
        f"台词来源：{source}\n"
        f"台词行：\n{dialog_text}\n\n"
        f"本次输入帧（共 {len(frames)} 张，帧文件名必须原样用于 evidence.frames）：\n{frame_lines}"
        f"{hook_note}"
    )
    tail = (
        f"请输出 SceneCard。scene_id 必须为 {scene_id}；evidence.ep 必须为 {ep}；"
        f"evidence.t 必须为 [{start:.3f}, {end:.3f}]；evidence.frames 只能从上述帧名中选。"
    )

    anchor_items = [
        item for item in (_anchor_item(anchor) for anchor in anchors or []) if item
    ]
    # 参照帧若与场景帧混在同一条消息且排在前，模型会把首集宽景当成本场景
    # 证据（golden set 第二轮 R1/R3）；这里只与能对应上的角色关联并单独成消息。
    ref_urls = {
        name: data_url for name, data_url in (anchor_frames or []) if name and data_url
    }
    ref_entries: list[tuple[str, str, str, str]] = []
    text_only_items: list[tuple[str, str, str]] = []
    used_ref_frames: set[str] = set()
    for item in anchor_items:
        data_url = ref_urls.get(item[2])
        # 同一张参照帧只发一次图；无图或超出封顶的角色回落到纯文本锚点。
        if (
            len(ref_entries) < MAX_ANCHOR_IMAGES
            and data_url
            and item[2] not in used_ref_frames
        ):
            used_ref_frames.add(item[2])
            ref_entries.append((*item, data_url))
        else:
            text_only_items.append(item)

    content: list[dict] = [{"type": "text", "text": header}]
    if text_only_items:
        content.append({"type": "text", "text": _anchor_text_block(text_only_items)})
    for name, data_url in frames:
        content.append({"type": "text", "text": f"帧文件名：{name}"})
        content.append({"type": "image_url", "image_url": {"url": data_url}})
    content.append({"type": "text", "text": tail})

    messages: list[dict] = [{"role": "system", "content": L1_SYSTEM}]
    if ref_entries:
        ref_lines = [
            f"{char_key} = {desc}（参照帧：{ref_frame}）[参照图]"
            for char_key, desc, ref_frame, _url in ref_entries
        ]
        ref_text = (
            "以下是角色参照图，取自首集画面，仅用于识别角色身份；"
            "它们不是本场景的内容，本场景画面在最后一条消息中。"
            "禁止把参照图中的动作/位置/道具写入场景卡；"
            "who 只能列出本场景帧中实际出现的人物。\n\n"
            + "\n".join(ref_lines)
        )
        ref_content: list[dict] = [{"type": "text", "text": ref_text}]
        for char_key, _desc, ref_frame, data_url in ref_entries:
            ref_content.append(
                {"type": "text", "text": f"参照图：{char_key}（{ref_frame}）"}
            )
            ref_content.append({"type": "image_url", "image_url": {"url": data_url}})
        messages.append({"role": "user", "content": ref_content})
    messages.append({"role": "user", "content": content})
    return messages


def build_l2_messages(
    episode: dict,
    scene_cards: list[Any],
    *,
    official_synopsis: str | None = None,
    dialogue_timeline: list[dict] | None = None,
) -> list[dict]:
    """组装 L2 消息；无场景卡时改用台词时间轴，并以对话轮次为节拍边界。"""

    meta = {
        "ep": episode.get("ep", 1),
        "duration": episode.get("duration"),
        "coverage": episode.get("coverage"),
        "coverage_level": episode.get("coverage_level"),
        "low_subtitle": episode.get("low_subtitle"),
        "subtitle_sources": episode.get("subtitle_sources") or [],
        "asr_pending_review": episode.get("asr_pending_review", False),
    }
    cards = [_as_jsonable(card) for card in scene_cards]
    timeline_block = _json_block(dialogue_timeline or [])
    if cards:
        # L1 按覆盖率分档只补部分场景，未覆盖场景的台词必须继续作为 L2 证据，
        # 否则高/中字幕剧的后半集会被系统性漏拆。
        evidence_block = (
            "本集场景卡（L1 观察事实，若使用必须保留其中证据原值，不得改写）：\n"
            + _json_block(cards)
            + "\n\n本集完整台词时间轴（用于补全 L1 未覆盖场景；无场景卡的场面不得写画面结论）：\n"
            + timeline_block
        )
        fallback_note = (
            "L1 场景卡可用：有卡的场景优先引用场景卡；无卡场景以台词时间轴为证据。"
        )
    else:
        evidence_block = (
            "L1 已跳过（无帧或视觉模型不可用）。以下为台词时间轴，"
            "请以对话轮次为节拍边界：\n"
            + timeline_block
        )
        fallback_note = (
            "降级模式：按台词时间轴拆解，scene_refs 可留空，t 必须使用台词轮次的起止秒；"
            "画面类结论一律不写。"
        )

    synopsis = (official_synopsis or "").strip()
    synopsis_block = synopsis or "（无官方分集简介；conflict 固定 false，报告中注明无官方对照）"
    user_text = (
        f"集元数据：\n{_json_block(meta)}\n\n"
        f"官方分集简介（仅用于校验，不用于创作）：\n{synopsis_block}\n\n"
        f"{evidence_block}\n\n"
        f"{fallback_note}\n"
        "请输出 EpisodeCard。emotion 按「本集给观众的净情绪感受」打标，"
        "不是角色自身情绪；每个节拍、钩子与债/糖都必须带 evidence；"
        "ASR 来源的台词证据标「待核」。"
    )
    return [
        {"role": "system", "content": L2_SYSTEM},
        {"role": "user", "content": user_text},
    ]


def _character_scope_block(
    character_names: dict[int, list[str]] | None,
) -> str:
    """把各集 L1 场景卡的 who 去重后注入 L3/L4。

    L3/L4 输入只有 L2 集卡，集卡摘要里的人物称呼可能退化成「男生/女生」；
    显式给出角色键集合，才能保证债账本与借鉴清单沿用同一套角色名。
    """

    rows: list[str] = []
    for ep, names in sorted((character_names or {}).items()):
        cleaned: list[str] = []
        for raw in names or []:
            name = str(raw).strip()
            if name and name not in cleaned:
                cleaned.append(name)
        if cleaned:
            rows.append(f"EP{ep}：{'、'.join(cleaned)}")
    if not rows:
        return ""
    return (
        "角色键集合（来自各集 L1 场景卡 who 去重；债务对象、见证人、信息差主体与"
        "借鉴清单人物只能使用下列名称；集合外人物写「未知角色」；禁止「男生」"
        "「女生」「男主」「女主」等泛称或新起描述性称呼）：\n"
        + "\n".join(rows)
    )


def build_l3_messages(
    episode_cards: list[Any],
    *,
    partial: bool = False,
    character_names: dict[int, list[str]] | None = None,
) -> list[dict]:
    """组装 L3 消息；单集样本时显式告知可空字段与禁止脑补。"""

    partial_note = (
        "当前只有 1 集样本：债账本与信息差账本照常输出；"
        "villain_escalations 与 victory_rhythm 无跨集证据时输出空数组，partial=true。"
        if partial
        else "当前为多集样本：账本需覆盖所有可证实的加码与兑现窗口。"
    )
    scope = _character_scope_block(character_names)
    scope_block = f"{scope}\n\n" if scope else ""
    user_text = (
        f"{scope_block}{partial_note}\n\n"
        f"L2 集卡：\n{_json_block(episode_cards)}\n\n"
        "请输出 ArcCard。每笔债的 established_at 必须来自输入集号与时间戳；"
        "没有证据的加码、反派事件或胜场不要写。\n"
        "输出必须是单个 JSON 对象，严格包含 debts、info_gaps、"
        "villain_escalations、victory_rhythm、partial 五个字段；"
        "四个账本字段必须是数组（无内容时为 []），不要省略字段，"
        "不要输出 Markdown、代码块围栏或任何解释文字。"
    )
    return [
        {"role": "system", "content": L3_SYSTEM},
        {"role": "user", "content": user_text},
    ]


def build_l4_messages(
    arc_cards: list[Any],
    episode_cards: list[Any],
    *,
    data_card: dict | None = None,
    partial: bool = False,
    character_names: dict[int, list[str]] | None = None,
) -> list[dict]:
    """组装 L4 消息；单集样本强制标注 partial 与分布口径说明。"""

    partial_note = (
        f"当前只有 1 集样本：partial=true，hook_distribution_note 必须为「{SINGLE_EPISODE_NOTE}」；"
        "钩子分布只统计本集，不要假装代表全剧。"
        if partial
        else "当前为多集样本：钩子分布按全部已分析集数统计。"
    )
    data_block = _json_block(data_card) if data_card else "（无数据卡）"
    scope = _character_scope_block(character_names)
    scope_block = f"{scope}\n\n" if scope else ""
    user_text = (
        f"{scope_block}{partial_note}\n\n"
        f"L3 弧卡：\n{_json_block(arc_cards)}\n\n"
        f"L2 集卡：\n{_json_block(episode_cards)}\n\n"
        f"数据卡：\n{data_block}\n\n"
        "请输出 ShowCard。engines 每条附 evidence_eps；positioning 与 structure "
        "按全剧视角归纳（单集无法归纳结构时 structure=null）；借鉴清单第 9 问固定为"
        "「集末钩子怎么留」；所有答案带 evidence，无证据的问题不要编造。"
    )
    return [
        {"role": "system", "content": L4_SYSTEM},
        {"role": "user", "content": user_text},
    ]
