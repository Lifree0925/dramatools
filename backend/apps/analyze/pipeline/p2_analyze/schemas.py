"""四层拆解卡片的 Pydantic 模型。

字段与《视频拆解AI工作流文档》第 2 节对齐；枚举值用 Literal 收紧，
让 Provider 的 JSON Schema 能直接约束模型输出，避免自由文本漂移。
"""

from __future__ import annotations

from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# 词表移入轻量模块；此处 re-export 保持既有引用方兼容
from apps.analyze.pipeline.hook_categories import HOOK_CATEGORIES

HookCategory = Literal["危机", "反转", "揭秘", "误会", "新角色新威胁", "情感未决"]
EngineName = Literal["逆袭", "虐恋", "复仇", "身份错位"]
EpisodeFunction = Literal["定调", "任务", "升温", "中点", "情绪债最大", "高潮"]
ShotType = Literal["近景", "中景", "过肩", "对切"]
VictoryType = Literal["小胜", "中胜", "大胜"]
DebtSugarType = Literal["debt", "sugar", "neutral"]


class StrictCard(BaseModel):
    """卡片基类：拒绝未定义字段，防止模型夹带解释性文字。"""

    model_config = ConfigDict(extra="forbid")


class EvidenceRef(StrictCard):
    """可抽检的证据引用：集号 + 秒级区间 + 输入中真实存在的帧名。"""

    ep: int = Field(ge=1, description="集号")
    t: tuple[float, float] = Field(description="[起始秒, 结束秒]，必须来自输入的时间戳")
    frames: list[str] = Field(
        default_factory=list,
        description="帧文件名，只能使用输入里给出的帧名；无帧时留空",
    )

    @field_validator("t")
    @classmethod
    def _validate_time_range(cls, value: tuple[float, float]) -> tuple[float, float]:
        if value[0] < 0 or value[1] < value[0]:
            raise ValueError("时间范围必须满足 0 <= 起始秒 <= 结束秒")
        return value


class OnScreenText(StrictCard):
    """画面文字观察。"""

    burned_subtitle: str = Field(default="", description="画面上烧录的字幕原文")
    ui_overlay: str = Field(default="", description="平台 UI 文字（账号、标签、贴纸等）")
    conflict_with_dialog: bool = Field(
        default=False,
        description="画面文字与台词/字幕内容矛盾时为 true",
    )

    @field_validator("burned_subtitle", "ui_overlay", mode="before")
    @classmethod
    def _none_to_empty(cls, value: object) -> object:
        # 多模态模型对「无文字」常输出 null 而非空字符串
        return "" if value is None else value


class SceneCard(StrictCard):
    """L1 场景卡：只记录帧上可观察的事实。"""

    scene_id: str = Field(pattern=r"^EP\d+-S\d+$", description="场景 ID，如 EP1-S1")
    who: list[str] = Field(default_factory=list, description="画面中出现的角色名或「未知角色」")
    location: str = Field(default="", description="场景/地点/光线时段")
    physical_action: str = Field(
        default="",
        description="静态帧可推断的动作与站位关系，不写帧间连续动作",
    )
    emotion: list[str] = Field(default_factory=list, description="画面可见的主要角色表情情绪")
    wardrobe_props: list[str] = Field(
        default_factory=list,
        description="可用于角色锚点的服装道具特征",
    )
    shot_type: ShotType = Field(description="近景/中景/过肩/对切")
    on_screen_text: OnScreenText = Field(default_factory=OnScreenText)
    review: bool = Field(default=False, description="角色身份不确定时标红")
    evidence: EvidenceRef

    @field_validator("location", "physical_action", mode="before")
    @classmethod
    def _none_to_empty(cls, value: object) -> object:
        # 与 OnScreenText 同理：模型对「无法观察」可能输出 null
        return "" if value is None else value


class Beat(StrictCard):
    """L2 集节拍：1–3 句，可落到场景与时间戳。"""

    seq: int = Field(ge=1, description="节拍序号，从 1 开始")
    summary: str = Field(min_length=1, max_length=300, description="1–3 句节拍摘要")
    scene_refs: list[str] = Field(
        default_factory=list,
        description="引用的场景 ID；L1 跳过时按对话轮次降级，可留空",
    )
    t: tuple[float, float] = Field(description="[起始秒, 结束秒]")

    @field_validator("t")
    @classmethod
    def _validate_time_range(cls, value: tuple[float, float]) -> tuple[float, float]:
        if value[0] < 0 or value[1] < value[0]:
            raise ValueError("时间范围必须满足 0 <= 起始秒 <= 结束秒")
        return value


class EndingHook(StrictCard):
    """L2 结尾钩子：六分类 + 1–5 强度。"""

    category: HookCategory
    strength: int = Field(ge=1, le=5, description="悬念强度 1–5")
    evidence: EvidenceRef


class DebtSugarNet(StrictCard):
    """L2 本集债/糖净值。"""

    type: DebtSugarType = Field(description="debt=加债，sugar=发糖，neutral=基本持平")
    content: str = Field(min_length=1, description="具体的债或糖内容")
    public_witness: bool = Field(default=False, description="该债/糖是否有公开见证人")
    evidence: EvidenceRef


class EpisodeEmotion(StrictCard):
    """L2 本集情绪打标：观众净感受的爽虐方向与烈度，供情绪趋势图渲染。"""

    valence: int = Field(
        ge=-3,
        le=3,
        description="-3 极致受辱/虐点，0 中性过渡，+3 极致爽点/释放",
    )
    intensity: int = Field(
        ge=1,
        le=5,
        description="情绪烈度 1–5，与 valence 无关（中性集也可有高烈度）",
    )
    reason: str = Field(
        min_length=1,
        max_length=120,
        description="一句话依据：本集触发情绪的核心事件",
    )

    @model_validator(mode="before")
    @classmethod
    def _repair_common_drift(cls, value: Any) -> Any:
        # reason 被写成事件列表是快速模型的常见漂移；valence/intensity 仍走
        # 范围校验，爽虐方向与烈度判断错误不应被自动修正。
        if isinstance(value, dict):
            if len(value) == 1:
                only_key, only_value = next(iter(value.items()))
                if only_key.lower() in (
                    "episodeemotion",
                    "episode_emotion",
                ) and isinstance(only_value, dict):
                    value = only_value
            reason = value.get("reason")
            if isinstance(reason, list):
                value["reason"] = "；".join(
                    str(item).strip() for item in reason if str(item).strip()
                )
        return value


class EpisodeCard(StrictCard):
    """L2 集卡。"""

    ep: int = Field(ge=1)
    beats: list[Beat] = Field(min_length=1)
    ep_function: EpisodeFunction
    emotion: EpisodeEmotion = Field(
        description="本集给观众的净情绪感受（爽虐方向与烈度）",
    )
    ending_hook: EndingHook
    debt_sugar_net: DebtSugarNet
    reversal_count: int = Field(ge=0)
    reversal_positions: list[int] = Field(
        default_factory=list,
        description="发生反转的节拍 seq 列表",
    )
    conflict: bool = Field(
        default=False,
        description="官方简介与视频内容冲突时为 true，交人工裁决",
    )

    @model_validator(mode="after")
    def _validate_reversals(self) -> EpisodeCard:
        if self.reversal_count != len(self.reversal_positions):
            raise ValueError("reversal_count 必须等于 reversal_positions 的数量")
        for position in self.reversal_positions:
            if position < 1 or position > len(self.beats):
                raise ValueError("reversal_positions 必须是已有节拍的 seq")
        return self


class EstablishedAt(StrictCard):
    """债务立债时刻：集号 + 单点时间戳。"""

    ep: int = Field(ge=1)
    t: float = Field(ge=0, description="立债时刻（秒）")


class Escalation(StrictCard):
    """债务加码事件，必须能回溯到集号与时间戳。"""

    content: str = Field(
        min_length=1,
        description="加码事件；人物使用输入角色键（角色A/角色B…），禁止男生/女生等泛称",
    )
    ep: int = Field(ge=1)
    t: float = Field(ge=0)


class DebtItem(StrictCard):
    """L3 情绪债账本条目。"""

    content: str = Field(
        min_length=1,
        description="债的具体内容；人物使用输入角色键（角色A/角色B…），禁止男生/女生等泛称",
    )
    established_at: EstablishedAt
    witnesses: list[str] = Field(
        default_factory=list,
        description="见证人角色键列表，必须来自输入角色键集合",
    )
    escalations: list[Escalation] = Field(
        default_factory=list,
        description="加码事件；单集样本没有跨集加码时留空",
    )
    expected_payoff_episode: int | None = Field(
        default=None,
        ge=1,
        description="预计兑现集号；单集样本无法判断时为 null",
    )


class InfoGapWhen(StrictCard):
    """信息差发生时刻。"""

    ep: int = Field(ge=1)
    t: float = Field(ge=0, description="发生时刻（秒）")


class InfoGap(StrictCard):
    """L3 信息差账本条目。"""

    who_knows_what: str = Field(
        min_length=1,
        description="谁在何时知道了什么；人物使用输入角色键（角色A/角色B…），禁止男生/女生等泛称",
    )
    when: InfoGapWhen
    audience_knows_more: bool = Field(description="观众是否比角色多知道")


class VillainEscalation(StrictCard):
    """L3 反派加码序列条目。"""

    content: str = Field(min_length=1)
    ep: int = Field(ge=1)
    t: float = Field(ge=0)


class VictoryBeat(StrictCard):
    """L3 小胜/中胜/大胜节奏表条目。"""

    type: VictoryType
    ep: int = Field(ge=1)
    evidence: EvidenceRef


# ArcCard 的四个账本字段；漂移修复时逐项处理
ARC_LIST_KEYS = ("debts", "info_gaps", "villain_escalations", "victory_rhythm")


class ArcCard(StrictCard):
    """L3 弧卡；单集素材下只保留可证实的账本，标 partial。"""

    model_config = ConfigDict(extra="forbid")

    debts: list[DebtItem] = Field(default_factory=list)
    info_gaps: list[InfoGap] = Field(default_factory=list)
    villain_escalations: list[VillainEscalation] = Field(default_factory=list)
    victory_rhythm: list[VictoryBeat] = Field(default_factory=list)
    partial: bool = Field(default=False, description="单集样本的降级弧卡标记")

    @model_validator(mode="before")
    @classmethod
    def _repair_common_drift(cls, value: Any) -> Any:
        # 快速模型常见的结构漂移：包一层外壳、dict 写成单对象、null/字符串
        # 污染列表字段。逐项修复比整单丢弃更划算，字段语义由子项校验兜底。
        if isinstance(value, dict):
            if len(value) == 1:
                only_key, only_value = next(iter(value.items()))
                if only_key.lower() in ("arccard", "arc_card") and isinstance(only_value, dict):
                    value = only_value
            for key in ARC_LIST_KEYS:
                raw = value.get(key)
                if raw is None:
                    value[key] = []
                elif isinstance(raw, dict):
                    value[key] = [raw]
                elif isinstance(raw, (str, int, float, bool)):
                    # 无法结构化的内容直接丢弃，保留其余账本
                    value.pop(key, None)
            # victory_rhythm 的 evidence 是嵌套结构（ep/t/frames），模型常
            # 简化成描述字符串：这样的条目无法定位证据，整条丢弃。
            # 构造参数里的模型实例与缺 evidence 的条目交给子项校验，不在此过滤。
            beats = value.get("victory_rhythm")
            if isinstance(beats, list):
                kept: list[Any] = []
                for item in beats:
                    if isinstance(item, BaseModel):
                        kept.append(item)
                    elif isinstance(item, dict):
                        evidence = item.get("evidence")
                        if evidence is None or isinstance(evidence, dict):
                            # 缺 evidence 留给子项校验报缺失；字符串 evidence 无法
                            # 定位证据，整条丢弃
                            kept.append(item)
                value["victory_rhythm"] = kept
            if not isinstance(value.get("partial"), bool):
                value["partial"] = False
        return value


class EngineMatch(StrictCard):
    """L4 引擎识别：可多标，每个引擎必须附判断依据的集号。"""

    engine: EngineName
    evidence_eps: list[int] = Field(min_length=1, description="判断依据所在集号")


class HookSample(StrictCard):
    """L4 逐集钩子样本。"""

    ep: int = Field(ge=1)
    category: HookCategory
    strength: int = Field(ge=1, le=5)


class HookAnalysis(StrictCard):
    """L4 追更钩子分析。"""

    per_episode: list[HookSample] = Field(default_factory=list)
    intensity_curve_note: str = Field(
        default="",
        description="悬念强度曲线与高潮兑现节奏的描述",
    )


class BorrowItem(StrictCard):
    """L4 借鉴清单条目（10 问）。"""

    q_no: int = Field(ge=1, le=10, description="问题编号 1–10，第 9 问固定为「集末钩子怎么留」")
    question: str = Field(min_length=1)
    answer: str = Field(
        min_length=1,
        description="借鉴答案；人物使用输入角色键（角色A/角色B…），禁止男生/女生等泛称",
    )
    evidence: EvidenceRef = Field(description="支撑答案的集号+时间戳+帧名引用")


def empty_hook_distribution() -> dict[HookCategory, int]:
    """六分类全量计数，保证统计面板始终拿到完整键。"""

    # 词表是普通 tuple[str]，构造出的键必然全部来自 HookCategory 字面量
    return cast(dict[HookCategory, int], {category: 0 for category in HOOK_CATEGORIES})


class Positioning(StrictCard):
    """L4 爆款定位：题材外壳与情绪内核分离。"""

    emotion_core: str = Field(
        min_length=1,
        description="情绪内核：让观众持续想看的核心情绪链，如「受辱→隐忍→掉马→当众打脸」",
    )
    genre_shell: str = Field(
        min_length=1,
        description="题材外壳：如「离婚逆袭」「真假千金」「赘婿翻身」",
    )
    target_audience: str = Field(
        min_length=1,
        description="目标观众一句话，如「30+ 女性，代入被轻视后逆袭的爽感」",
    )


class StructureBlock(StrictCard):
    """L4 全剧结构骨架的单段。"""

    ep_range: str = Field(min_length=1, description="集段，如「1-3」")
    name: str = Field(min_length=1, description="阶段名，如「定调期」「升温期」「爆发期」")
    note: str = Field(
        min_length=1,
        description="一句话：这阶段完成了什么、情绪怎么走",
    )


class ShowStructure(StrictCard):
    """L4 全剧结构骨架：按集段归纳，不逐帧复述。"""

    blocks: list[StructureBlock] = Field(min_length=1)
    finale_hook: str = Field(
        default="",
        description="最后一集结尾强钩：怎么勾住观众去追后续剧集",
    )


class CharacterArc(StrictCard):
    """L4 人物分析：编剧写人物小传时要看的功能位、欲望、阻力与转变。"""

    name: str = Field(
        min_length=1,
        description="角色键，必须来自输入角色键集合；集合外人物写「未知角色」",
    )
    role: str = Field(
        min_length=1,
        description="戏剧功能位，如「主角」「对手」「关键配角」「情感线对象」",
    )
    want: str = Field(min_length=1, description="这个角色在已拆解剧集里想要什么")
    obstacle: str = Field(min_length=1, description="阻止他得手的主要阻力")
    arc: str = Field(
        min_length=1,
        description="从开场到当前进度发生的认知或处境转变；没有转变就写「暂未转变」",
    )
    evidence_eps: list[int] = Field(
        min_length=1, description="支撑判断的集号，必须来自已拆解集"
    )


class ShowCard(StrictCard):
    """L4 全剧卡；单集样本时 partial=true，分布统计只代表单集。"""

    engines: list[EngineMatch] = Field(default_factory=list)
    characters: list[CharacterArc] = Field(
        default_factory=list,
        description="关键人物分析：2–4 个功能位角色",
    )
    positioning: Positioning | None = Field(
        default=None,
        description="爆款定位；旧卡或结构漂移时为 null",
    )
    structure: ShowStructure | None = Field(
        default=None,
        description="全剧结构骨架；旧卡或单集样本无法归纳时为 null",
    )
    hook_analysis: HookAnalysis
    hook_distribution: dict[HookCategory, int] = Field(
        default_factory=empty_hook_distribution,
        description="六分类钩子计数，六个键必须齐全",
    )
    hook_distribution_note: str = Field(
        default="",
        description="单集样本时注明「单集样本，分布统计需多集」",
    )
    borrow_checklist: list[BorrowItem] = Field(default_factory=list)
    partial: bool = Field(default=False, description="单集样本的降级全剧卡标记")

    @model_validator(mode="before")
    @classmethod
    def _repair_common_drift(cls, value: Any) -> Any:
        # 与 ArcCard 相同的宽容策略：外壳解包、缺失对象字段回默认、
        # 污染列表逐项丢弃；partial 非布尔按 False 处理。
        if isinstance(value, dict):
            if len(value) == 1:
                only_key, only_value = next(iter(value.items()))
                if only_key.lower() in ("showcard", "show_card") and isinstance(only_value, dict):
                    value = only_value
            ha = value.get("hook_analysis")
            if ha is None or isinstance(ha, (str, int, float, bool, list)):
                # 缺失或被模型写坏的 hook_analysis 回默认；dict 与模型实例保留
                value["hook_analysis"] = {"per_episode": [], "intensity_curve_note": ""}
            hd = value.get("hook_distribution")
            if hd is None or isinstance(hd, (str, int, float, bool, list)):
                value["hook_distribution"] = {}
            for key in ("engines", "characters", "borrow_checklist"):
                raw = value.get(key)
                if raw is None:
                    value[key] = []
                elif isinstance(raw, dict):
                    value[key] = [raw]
                elif isinstance(raw, (str, int, float, bool)):
                    value.pop(key, None)
            # positioning/structure 是可选增强字段：外层结构写坏时整体置 None，
            # 不能因为定位块漂移就让整张全剧卡校验失败。
            positioning = value.get("positioning")
            if positioning is not None and not isinstance(positioning, (dict, BaseModel)):
                value["positioning"] = None
            elif isinstance(positioning, dict):
                if not positioning:
                    value["positioning"] = None
                elif len(positioning) == 1:
                    only_key, only_value = next(iter(positioning.items()))
                    if only_key.lower() == "positioning" and isinstance(only_value, dict):
                        value["positioning"] = only_value
            structure = value.get("structure")
            if structure is not None and not isinstance(structure, (dict, BaseModel)):
                value["structure"] = None
            elif isinstance(structure, dict):
                if not structure:
                    value["structure"] = None
                else:
                    if len(structure) == 1:
                        only_key, only_value = next(iter(structure.items()))
                        if only_key.lower() in (
                            "showstructure",
                            "show_structure",
                        ) and isinstance(only_value, dict):
                            structure = only_value
                            value["structure"] = structure
                    blocks = structure.get("blocks")
                    if blocks is None or isinstance(blocks, (str, int, float, bool)):
                        value["structure"] = None
                    elif isinstance(blocks, dict):
                        structure["blocks"] = [blocks]
                    elif isinstance(blocks, list):
                        kept = [item for item in blocks if isinstance(item, (dict, BaseModel))]
                        if kept:
                            structure["blocks"] = kept
                        else:
                            value["structure"] = None
                    finale_hook = structure.get("finale_hook")
                    if finale_hook is not None and not isinstance(finale_hook, str):
                        # 结尾钩被写成列表时拼成一句话，保留信息而不是整段丢弃
                        if isinstance(finale_hook, list):
                            structure["finale_hook"] = "；".join(
                                str(item).strip()
                                for item in finale_hook
                                if str(item).strip()
                            )
                        else:
                            structure["finale_hook"] = str(finale_hook)
            if not isinstance(value.get("partial"), bool):
                value["partial"] = False
        return value

    @field_validator("hook_distribution")
    @classmethod
    def _complete_hook_distribution(
        cls, value: dict[HookCategory, int]
    ) -> dict[HookCategory, int]:
        # 模型可能只给出现过的分类；统计口径要求六类齐全，缺失按 0 补齐。
        completed = empty_hook_distribution()
        for category, count in value.items():
            if count < 0:
                raise ValueError("钩子分类计数不能为负数")
            completed[category] = count
        return completed

    @model_validator(mode="after")
    def _validate_checklist(self) -> ShowCard:
        numbers = [item.q_no for item in self.borrow_checklist]
        if len(numbers) != len(set(numbers)):
            raise ValueError("借鉴清单 q_no 不能重复")
        question9 = next(
            (item for item in self.borrow_checklist if item.q_no == 9),
            None,
        )
        if question9 is not None and "集末钩子怎么留" not in question9.question:
            raise ValueError("第 9 问必须是「集末钩子怎么留」")
        return self
