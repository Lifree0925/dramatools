"""角色锚点库（模板 v1.1）：构建、缓存、L1 注入与失败降级。"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p2_analyze import analyze as analyze_mod
from apps.analyze.pipeline.p2_analyze import char_anchors, l1_scene, prompts
from apps.analyze.pipeline.p2_analyze.provider import ProviderError
from apps.analyze.pipeline.p2_analyze.schemas import EvidenceRef, OnScreenText, SceneCard
from core.config import settings

FRAME_NAMES = ("ep1_s1_0.304.jpg", "ep1_s1_1.521.jpg")

ANCHORS = [
    {
        "char_key": "角色A",
        "desc": "长发眼镜女生，棕色毛衣",
        "ref_frame": "ep1_s1_0.304.jpg",
    },
    {
        "char_key": "角色B",
        "desc": "卷发男生，深蓝棒球服",
        "ref_frame": "ep1_s1_1.521.jpg",
    },
]


class _RecordingClient:
    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[list[dict], type]] = []

    def chat_json(self, messages, model, temperature=0.0, **kwargs):
        self.calls.append((messages, model))
        return self.responses.pop(0)


def _frames(names: tuple[str, ...] = FRAME_NAMES) -> list[tuple[str, str]]:
    return [(name, "data:image/jpeg;base64,AAAA") for name in names]


def _scene(frames: list[str] | None = None) -> dict:
    return {
        "id": "EP1-S1",
        "start": 0.0,
        "end": 4.0,
        "subtitle": [],
        "asr_text": "",
        "frames": frames if frames is not None else list(FRAME_NAMES),
    }


def _episode(scenes: list[dict]) -> dict:
    return {
        "ep": 1,
        "duration": 20.0,
        "coverage": 0.0,
        "coverage_level": "low",
        "low_subtitle": True,
        "subtitle_sources": [],
        "asr_pending_review": False,
        "scenes": scenes,
    }


def _scene_card(scene_id: str = "EP1-S1") -> SceneCard:
    return SceneCard(
        scene_id=scene_id,
        who=["角色A", "角色B"],
        location="学校走廊",
        physical_action="第 1 帧可见角色A站在储物柜前",
        emotion=["平静"],
        wardrobe_props=["眼镜"],
        shot_type="中景",
        on_screen_text=OnScreenText(),
        review=False,
        evidence=EvidenceRef(ep=1, t=(0.0, 4.0), frames=[FRAME_NAMES[0]]),
    )


def _write_cache(tmp_path: Path, anchors: list[dict]) -> Path:
    path = tmp_path / "work" / "7" / char_anchors.ANCHOR_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"video_id": 7, "ep": 1, "anchors": anchors}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


# ---------- 锚点库构建 ----------


def test_build_anchors_extracts_and_persists(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _RecordingClient([ANCHORS])

    anchors = char_anchors.build_anchors(_frames(), client, video_id=7, ep=1)

    assert anchors == ANCHORS
    assert len(client.calls) == 1
    assert client.calls[0][1] is char_anchors.AnchorLibrary
    system = client.calls[0][0][0]["content"]
    user = client.calls[0][0][1]["content"]
    assert "只输出一个 JSON 数组" in system
    assert any(part.get("type") == "image_url" for part in user)

    payload = json.loads(
        (tmp_path / "work" / "7" / char_anchors.ANCHOR_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert payload["video_id"] == 7
    assert payload["ep"] == 1
    assert payload["anchors"] == ANCHORS


def test_build_anchors_accepts_object_wrapper(monkeypatch, tmp_path: Path) -> None:
    # GLM 的 json_object 模式可能把顶层数组包成 {"anchors": [...]}
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _RecordingClient([{"anchors": ANCHORS}])

    anchors = char_anchors.build_anchors(_frames(), client, video_id=7)

    assert anchors == ANCHORS


def test_build_anchors_retries_empty_result_and_persists_success(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _RecordingClient([[], ANCHORS])

    anchors = char_anchors.build_anchors(_frames(), client, video_id=7)

    assert anchors == ANCHORS
    assert len(client.calls) == 2
    payload = json.loads(
        (tmp_path / "work" / "7" / char_anchors.ANCHOR_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert payload["anchors"] == ANCHORS


def test_build_anchors_returns_empty_after_two_attempts_and_writes_empty_cache(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _RecordingClient([[], []])

    assert char_anchors.build_anchors(_frames(), client, video_id=7) == []
    assert len(client.calls) == 2
    # 空结果落盘用于追溯；读取侧把空缓存当无效，下次分析仍会重建。
    payload = json.loads(
        (tmp_path / "work" / "7" / char_anchors.ANCHOR_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert payload["anchors"] == []


def test_build_anchors_stops_after_two_empty_attempts(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _RecordingClient([[], [], ANCHORS])

    assert char_anchors.build_anchors(_frames(), client, video_id=7) == []
    assert len(client.calls) == 2


def test_empty_anchor_cache_is_treated_as_missing(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_cache(tmp_path, [])
    client = _RecordingClient([ANCHORS])

    anchors = char_anchors.build_anchors(_frames(), client, video_id=7)

    assert anchors == ANCHORS
    assert len(client.calls) == 1
    payload = json.loads(
        (tmp_path / "work" / "7" / char_anchors.ANCHOR_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert payload["anchors"] == ANCHORS


def test_build_anchors_injects_known_characters_into_prompt(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _RecordingClient([ANCHORS])
    known = [
        {"char_key": "角色A", "desc": "长发眼镜女生"},
        {"char_key": "角色B", "desc": "卷发男生"},
    ]

    char_anchors.build_anchors(
        _frames(), client, video_id=7, known_characters=known
    )

    user_text = json.dumps(client.calls[0][0][1]["content"], ensure_ascii=False)
    assert "已知角色 角色A = 长发眼镜女生" in user_text
    assert "已知角色 角色B = 卷发男生" in user_text
    assert "匹配已知角色时以面部、发型、体型为准；服装换装不作为换人依据" in user_text
    assert "优先复用已知 char_key（同一人物必须沿用原键），仅新人物使用新键" in user_text
    assert "不得把新人物映射到已确认属于其他人物的键" in user_text
    # 纯文本已知角色没有参照图，不应误标「参照图见下」
    assert "参照图见下" not in user_text


def test_build_anchors_without_known_characters_omits_project_block(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _RecordingClient([ANCHORS])

    char_anchors.build_anchors(_frames(), client, video_id=7)

    user_text = json.dumps(client.calls[0][0][1]["content"], ensure_ascii=False)
    assert "项目已知角色" not in user_text


# ---------- 已知角色参照图解析 ----------


def _write_frame(tmp_path: Path, video_id, name: str, payload: bytes) -> Path:
    path = tmp_path / "work" / str(video_id) / "frames" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def test_resolve_known_frames_uses_latest_appearance(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_frame(tmp_path, 11, "ep1_s1_old.jpg", b"old-frame")
    _write_frame(tmp_path, 13, "ep1_s1_new.jpg", b"new-frame")
    known = [
        {
            "char_key": "角色C",
            "desc": "深棕色短发男生",
            "appearances": [
                {"video_id": 11, "ep_no": 1, "ref_frame": "ep1_s1_old.jpg"},
                {"video_id": 13, "ep_no": 2, "ref_frame": "ep1_s1_new.jpg"},
            ],
        }
    ]

    resolved = char_anchors.resolve_known_frames(known)

    assert len(resolved) == 1
    char_key, desc, frame = resolved[0]
    assert (char_key, desc) == ("角色C", "深棕色短发男生")
    assert frame is not None
    filename, data_url = frame
    assert filename == "ep1_s1_new.jpg"
    assert data_url.startswith("data:image/jpeg;base64,")
    assert base64.b64decode(data_url.split(",", 1)[1]) == b"new-frame"


def test_resolve_known_frames_keeps_text_when_frame_missing(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    known = [
        {
            "char_key": "角色C",
            "desc": "深棕色短发男生",
            "appearances": [
                {"video_id": 13, "ep_no": 2, "ref_frame": "missing.jpg"}
            ],
        },
        {"char_key": "角色D", "desc": "短卷发男生", "appearances": []},
    ]

    resolved = char_anchors.resolve_known_frames(known)

    # 缺图角色不能丢：身份文本仍要注入锚点提取
    assert [(item[0], item[1]) for item in resolved] == [
        ("角色C", "深棕色短发男生"),
        ("角色D", "短卷发男生"),
    ]
    assert [item[2] for item in resolved] == [None, None]


def test_resolve_known_frames_caps_characters_and_dedupes(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    known = [
        {"char_key": f"角色{key}", "desc": f"人物{key}", "appearances": []}
        for key in "ABCDE"
    ]
    known.append({"char_key": "角色A", "desc": "重复条目", "appearances": []})

    resolved = char_anchors.resolve_known_frames(known)

    assert [item[0] for item in resolved] == ["角色A", "角色B", "角色C", "角色D"]
    assert resolved[0][1] == "人物A"


def test_build_anchors_sends_known_reference_images(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_frame(tmp_path, 13, "ep2_ref.jpg", b"face-frame")
    client = _RecordingClient([ANCHORS])
    known = [
        {
            "char_key": "角色C",
            "desc": "深棕色短发男生",
            "appearances": [
                {"video_id": 13, "ep_no": 2, "ref_frame": "ep2_ref.jpg"}
            ],
        }
    ]

    char_anchors.build_anchors(
        _frames(), client, video_id=7, known_characters=known
    )

    content = client.calls[0][0][1]["content"]
    user_text = json.dumps(content, ensure_ascii=False)
    assert "已知角色 角色C = 深棕色短发男生（参照图见下）" in user_text
    assert "参照图：已知角色 角色C = 深棕色短发男生" in user_text
    assert "本集输入帧" in user_text
    # 已知角色 1 张 + 本集输入 2 张
    image_parts = [part for part in content if part.get("type") == "image_url"]
    assert len(image_parts) == len(FRAME_NAMES) + 1
    rule_text = "\n".join(
        part.get("text", "") for part in content if part.get("type") == "text"
    )
    assert (
        "已知角色的参照图仅用于身份识别；本场景中面部/发型/体型与参照图一致的人物"
        "（即使换装/穿制服）必须沿用该已知 char_key" in rule_text
    )
    assert "禁止把已知角色分配给不相符的人物（宁可新建键）" in rule_text
    assert "ref_frame 只能从本集输入帧文件名中选择" in rule_text


def test_build_anchor_messages_renders_known_entries_with_frames() -> None:
    known = [
        ("角色C", "深棕色短发男生", ("ep2_ref.jpg", "data:image/jpeg;base64,BBBB")),
        ("角色D", "短卷发男生", None),
    ]

    messages = prompts.build_anchor_messages(
        _frames(), 2, known_characters=known
    )

    content = messages[1]["content"]
    text = "\n".join(
        part.get("text", "") for part in content if part.get("type") == "text"
    )
    assert "已知角色 角色C = 深棕色短发男生（参照图见下）" in text
    assert "已知角色 角色D = 短卷发男生" in text
    assert "已知角色 角色D = 短卷发男生（参照图见下）" not in text
    image_parts = [part for part in content if part.get("type") == "image_url"]
    assert len(image_parts) == len(FRAME_NAMES) + 1
    assert image_parts[0]["image_url"]["url"] == "data:image/jpeg;base64,BBBB"
    assert "参照图：已知角色 角色C" in text
    assert "不是本集输入帧" in text


def test_load_known_characters_keeps_appearances(tmp_path: Path) -> None:
    registry_path = _registry_file(tmp_path)
    char_anchors.merge_into_registry(registry_path, ANCHORS, 11, 1)

    known = char_anchors.load_known_characters(registry_path)

    assert known[0]["char_key"] == "角色A"
    assert known[0]["desc"] == ANCHORS[0]["desc"]
    assert known[0]["appearances"] == [
        {"video_id": 11, "ep_no": 1, "ref_frame": ANCHORS[0]["ref_frame"]}
    ]


# ---------- 项目级角色注册表 ----------


def _registry_file(tmp_path: Path) -> Path:
    return tmp_path / "work" / "project_1" / char_anchors.ANCHOR_FILENAME


def test_merge_into_registry_accumulates_and_dedupes(tmp_path: Path) -> None:
    registry_path = _registry_file(tmp_path)

    char_anchors.merge_into_registry(registry_path, ANCHORS, 11, 1)
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    assert payload["project_id"] == 1
    assert [item["char_key"] for item in payload["characters"]] == ["角色A", "角色B"]
    assert payload["characters"][0]["appearances"] == [
        {
            "video_id": 11,
            "ep_no": 1,
            "ref_frame": ANCHORS[0]["ref_frame"],
        }
    ]

    # 同一集重复合并（续跑/缓存复用）不应产生重复 appearance
    char_anchors.merge_into_registry(registry_path, ANCHORS, 11, 1)
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    assert len(payload["characters"][0]["appearances"]) == 1
    assert len(payload["characters"][1]["appearances"]) == 1

    # 下一集复用原键并出现新角色：原键追加集，新键直接加入
    new_anchor = {
        "char_key": "角色C",
        "desc": "棒球服男生",
        "ref_frame": "ep2_s1_1.jpg",
    }
    char_anchors.merge_into_registry(
        registry_path, [ANCHORS[0], new_anchor], 13, 2
    )
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    by_key = {item["char_key"]: item for item in payload["characters"]}
    assert list(by_key) == ["角色A", "角色B", "角色C"]
    assert [(a["video_id"], a["ep_no"]) for a in by_key["角色A"]["appearances"]] == [
        (11, 1),
        (13, 2),
    ]
    assert [(a["video_id"], a["ep_no"]) for a in by_key["角色B"]["appearances"]] == [
        (11, 1)
    ]
    assert by_key["角色C"]["desc"] == "棒球服男生"
    assert [(a["video_id"], a["ep_no"]) for a in by_key["角色C"]["appearances"]] == [
        (13, 2)
    ]
    # 已有角色的 desc 保持首次定义，避免跨集反复覆盖
    assert by_key["角色A"]["desc"] == ANCHORS[0]["desc"]


def _merge_anchor(
    registry_path: Path,
    *,
    char_key: str = "角色A",
    desc: str,
    video_id: int,
    ep_no: int,
    ref_frame: str = "ref.jpg",
) -> None:
    char_anchors.merge_into_registry(
        registry_path,
        [{"char_key": char_key, "desc": desc, "ref_frame": ref_frame}],
        video_id,
        ep_no,
    )


def test_merge_into_registry_creates_initial_state(tmp_path: Path) -> None:
    registry_path = _registry_file(tmp_path)

    char_anchors.merge_into_registry(registry_path, ANCHORS, 11, 1)

    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    by_key = {item["char_key"]: item for item in payload["characters"]}
    assert by_key["角色A"]["states"] == [
        {
            "ep_no": 1,
            "video_id": 11,
            "desc": ANCHORS[0]["desc"],
            "ref_frame": ANCHORS[0]["ref_frame"],
        }
    ]
    assert by_key["角色A"]["desc"] == ANCHORS[0]["desc"]


def test_merge_into_registry_similar_desc_keeps_state(tmp_path: Path) -> None:
    registry_path = _registry_file(tmp_path)
    _merge_anchor(
        registry_path,
        desc="长发眼镜女生，棕色毛衣",
        video_id=11,
        ep_no=1,
        ref_frame="ep1_ref.jpg",
    )

    # 同一造型的措辞微调不应记成新状态，只追加 appearance
    _merge_anchor(
        registry_path,
        desc="长发眼镜女生，棕色毛衣，戴黑框眼镜",
        video_id=12,
        ep_no=2,
        ref_frame="ep2_ref.jpg",
    )

    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    entry = payload["characters"][0]
    assert len(entry["states"]) == 1
    assert entry["desc"] == "长发眼镜女生，棕色毛衣"
    assert [(item["video_id"], item["ep_no"]) for item in entry["appearances"]] == [
        (11, 1),
        (12, 2),
    ]


def test_merge_into_registry_different_desc_adds_state(tmp_path: Path) -> None:
    registry_path = _registry_file(tmp_path)
    _merge_anchor(
        registry_path,
        desc="长发眼镜女生，棕色毛衣",
        video_id=11,
        ep_no=1,
        ref_frame="ep1_ref.jpg",
    )

    # 换装/身份变化：描述实质不同，记新状态并让顶层描述跟随最新状态
    _merge_anchor(
        registry_path,
        desc="华丽礼服女性，盘发镶钻头饰",
        video_id=12,
        ep_no=3,
        ref_frame="ep3_ref.jpg",
    )

    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    entry = payload["characters"][0]
    assert entry["desc"] == "华丽礼服女性，盘发镶钻头饰"
    assert entry["states"] == [
        {
            "ep_no": 1,
            "video_id": 11,
            "desc": "长发眼镜女生，棕色毛衣",
            "ref_frame": "ep1_ref.jpg",
        },
        {
            "ep_no": 3,
            "video_id": 12,
            "desc": "华丽礼服女性，盘发镶钻头饰",
            "ref_frame": "ep3_ref.jpg",
        },
    ]


def test_merge_into_registry_same_episode_skips_state_detection(
    tmp_path: Path,
) -> None:
    registry_path = _registry_file(tmp_path)
    _merge_anchor(
        registry_path,
        desc="长发眼镜女生，棕色毛衣",
        video_id=11,
        ep_no=1,
        ref_frame="ep1_ref.jpg",
    )
    _merge_anchor(
        registry_path,
        desc="华丽礼服女性，盘发镶钻头饰",
        video_id=12,
        ep_no=2,
        ref_frame="ep2_ref.jpg",
    )

    # 同一集缓存复用/续跑：即使描述再不同也不能再记节点或改顶层描述
    _merge_anchor(
        registry_path,
        desc="完全不同的陌生造型",
        video_id=12,
        ep_no=2,
        ref_frame="ep2_other.jpg",
    )

    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    entry = payload["characters"][0]
    assert len(entry["states"]) == 2
    assert entry["desc"] == "华丽礼服女性，盘发镶钻头饰"
    assert [(item["video_id"], item["ep_no"]) for item in entry["appearances"]] == [
        (11, 1),
        (12, 2),
    ]


def test_load_known_characters_uses_state_at_episode(tmp_path: Path) -> None:
    registry_path = _registry_file(tmp_path)
    _merge_anchor(
        registry_path,
        desc="长发眼镜女生，棕色毛衣",
        video_id=11,
        ep_no=1,
        ref_frame="ep1_ref.jpg",
    )
    _merge_anchor(
        registry_path,
        desc="华丽礼服女性，盘发镶钻头饰",
        video_id=12,
        ep_no=3,
        ref_frame="ep3_ref.jpg",
    )

    at_ep2 = char_anchors.load_known_characters(registry_path, ep=2)
    assert at_ep2[0]["desc"] == "长发眼镜女生，棕色毛衣"
    assert at_ep2[0]["states"][0]["ep_no"] == 1

    at_ep3 = char_anchors.load_known_characters(registry_path, ep=3)
    assert at_ep3[0]["desc"] == "华丽礼服女性，盘发镶钻头饰"

    # 不传集号保持旧口径：顶层描述就是最新状态
    default = char_anchors.load_known_characters(registry_path)
    assert default[0]["desc"] == "华丽礼服女性，盘发镶钻头饰"


def test_load_known_characters_falls_back_to_top_desc_without_states(
    tmp_path: Path,
) -> None:
    registry_path = _registry_file(tmp_path)
    registry_path.parent.mkdir(parents=True)
    registry_path.write_text(
        json.dumps(
            {
                "project_id": 1,
                "characters": [
                    {
                        "char_key": "角色A",
                        "desc": "旧格式描述",
                        "appearances": [
                            {
                                "video_id": 11,
                                "ep_no": 1,
                                "ref_frame": "ep1_ref.jpg",
                            }
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    known = char_anchors.load_known_characters(registry_path, ep=2)

    assert known[0]["desc"] == "旧格式描述"
    assert known[0]["states"] == []


def test_resolve_known_frames_filters_by_episode(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_frame(tmp_path, 11, "ep1_ref.jpg", b"ep1-frame")
    _write_frame(tmp_path, 12, "ep3_ref.jpg", b"ep3-frame")
    registry_path = _registry_file(tmp_path)
    _merge_anchor(
        registry_path,
        desc="长发眼镜女生，棕色毛衣",
        video_id=11,
        ep_no=1,
        ref_frame="ep1_ref.jpg",
    )
    _merge_anchor(
        registry_path,
        desc="华丽礼服女性，盘发镶钻头饰",
        video_id=12,
        ep_no=3,
        ref_frame="ep3_ref.jpg",
    )
    known = char_anchors.load_known_characters(registry_path)

    _, desc_at_ep2, frame_at_ep2 = char_anchors.resolve_known_frames(
        known, ep=2
    )[0]
    assert desc_at_ep2 == "长发眼镜女生，棕色毛衣"
    assert frame_at_ep2 is not None
    assert frame_at_ep2[0] == "ep1_ref.jpg"
    assert base64.b64decode(frame_at_ep2[1].split(",", 1)[1]) == b"ep1-frame"

    # 不传集号仍按最近 appearance 取景，保持既有调用行为
    _, desc_latest, frame_latest = char_anchors.resolve_known_frames(known)[0]
    assert desc_latest == "华丽礼服女性，盘发镶钻头饰"
    assert frame_latest is not None
    assert frame_latest[0] == "ep3_ref.jpg"

    anchors_at_ep2 = char_anchors.known_character_anchors(known, ep=2)
    assert anchors_at_ep2[0] == {
        "char_key": "角色A",
        "desc": "长发眼镜女生，棕色毛衣",
        "ref_frame": "ep1_ref.jpg",
        "ref_video_id": 11,
    }
    anchors_latest = char_anchors.known_character_anchors(known)
    assert anchors_latest[0]["desc"] == "华丽礼服女性，盘发镶钻头饰"
    assert anchors_latest[0]["ref_video_id"] == 12


def test_apply_registry_renames_merges_states(tmp_path: Path) -> None:
    registry_path = _registry_file(tmp_path)
    _merge_anchor(
        registry_path,
        char_key="角色A",
        desc="长发眼镜女生，棕色毛衣",
        video_id=11,
        ep_no=1,
        ref_frame="ep1_ref.jpg",
    )
    _merge_anchor(
        registry_path,
        char_key="角色B",
        desc="华丽礼服女性，盘发镶钻头饰",
        video_id=12,
        ep_no=2,
        ref_frame="ep2_ref.jpg",
    )

    merged = char_anchors.apply_registry_renames(
        registry_path,
        {"角色B": {"keep_key": "角色A", "keep_desc": "合并描述"}},
    )

    assert [item["char_key"] for item in merged["characters"]] == ["角色A"]
    entry = merged["characters"][0]
    assert [state["ep_no"] for state in entry["states"]] == [1, 2]
    # 顶层 desc 必须取集号最大的状态，而不是模型给的合并描述
    assert entry["desc"] == "华丽礼服女性，盘发镶钻头饰"
    assert [(item["video_id"], item["ep_no"]) for item in entry["appearances"]] == [
        (11, 1),
        (12, 2),
    ]


def test_apply_registry_renames_dedupes_same_episode_state(tmp_path: Path) -> None:
    registry_path = _registry_file(tmp_path)
    registry_path.parent.mkdir(parents=True)
    registry_path.write_text(
        json.dumps(
            {
                "project_id": 1,
                "characters": [
                    {
                        "char_key": "角色A",
                        "desc": "A 旧状态",
                        "appearances": [],
                        "states": [
                            {
                                "ep_no": 1,
                                "video_id": 11,
                                "desc": "A 旧状态",
                                "ref_frame": "a.jpg",
                            }
                        ],
                    },
                    {
                        "char_key": "角色B",
                        "desc": "B 最新状态",
                        "appearances": [],
                        "states": [
                            {
                                "ep_no": 1,
                                "video_id": 11,
                                "desc": "B 旧状态",
                                "ref_frame": "b.jpg",
                            },
                            {
                                "ep_no": 2,
                                "video_id": 11,
                                "desc": "B 最新状态",
                                "ref_frame": "b2.jpg",
                            },
                        ],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    merged = char_anchors.apply_registry_renames(
        registry_path,
        {"角色B": {"keep_key": "角色A", "keep_desc": "B 最新状态"}},
    )

    entry = merged["characters"][0]
    # 同 (video_id, ep_no) 的状态只保留先到节点，避免归一后重复
    assert [(state["ep_no"], state["desc"]) for state in entry["states"]] == [
        (1, "A 旧状态"),
        (2, "B 最新状态"),
    ]
    assert entry["desc"] == "B 最新状态"


def test_old_registry_without_states_works_end_to_end(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_frame(tmp_path, 11, "ep1_ref.jpg", b"old-frame")
    registry_path = _registry_file(tmp_path)
    registry_path.parent.mkdir(parents=True)
    registry_path.write_text(
        json.dumps(
            {
                "project_id": 1,
                "characters": [
                    {
                        "char_key": "角色A",
                        "desc": "旧格式描述",
                        "appearances": [
                            {
                                "video_id": 11,
                                "ep_no": 1,
                                "ref_frame": "ep1_ref.jpg",
                            }
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    registry = char_anchors.load_registry(registry_path)
    assert registry["characters"][0]["states"] == []

    known = char_anchors.load_known_characters(registry_path, ep=2)
    assert known[0]["desc"] == "旧格式描述"
    resolved = char_anchors.resolve_known_frames(known, ep=2)
    assert resolved[0][2] is not None
    assert resolved[0][2][0] == "ep1_ref.jpg"

    # 相似描述不补节点
    _merge_anchor(
        registry_path,
        desc="旧格式描述，加眼镜",
        video_id=12,
        ep_no=2,
        ref_frame="ep2_ref.jpg",
    )
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    assert payload["characters"][0]["states"] == []
    assert payload["characters"][0]["desc"] == "旧格式描述"

    # 差异足够大时才从旧数据升级出第一个状态节点
    _merge_anchor(
        registry_path,
        desc="新娘礼服女性，盘发镶钻头饰",
        video_id=13,
        ep_no=3,
        ref_frame="ep3_ref.jpg",
    )
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    assert [state["ep_no"] for state in payload["characters"][0]["states"]] == [3]
    assert payload["characters"][0]["desc"] == "新娘礼服女性，盘发镶钻头饰"


def test_merge_into_registry_recovers_from_corrupt_file(tmp_path: Path) -> None:
    registry_path = _registry_file(tmp_path)
    registry_path.parent.mkdir(parents=True)
    registry_path.write_text("{broken", encoding="utf-8")

    merged = char_anchors.merge_into_registry(registry_path, ANCHORS, 11, 1)

    assert [item["char_key"] for item in merged["characters"]] == ["角色A", "角色B"]
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    assert payload["characters"] == merged["characters"]


def test_load_known_characters_degrades_on_missing_or_corrupt_registry(
    tmp_path: Path,
) -> None:
    registry_path = _registry_file(tmp_path)

    assert char_anchors.load_known_characters(registry_path) == []

    registry_path.parent.mkdir(parents=True)
    registry_path.write_text("{broken", encoding="utf-8")
    assert char_anchors.load_known_characters(registry_path) == []


def test_build_anchors_uses_cache_without_model_call(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_cache(tmp_path, ANCHORS)
    client = _RecordingClient([])

    assert char_anchors.build_anchors(_frames(), client, video_id=7) == ANCHORS
    assert client.calls == []


def test_build_anchors_force_rebuilds_cache(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_cache(tmp_path, ANCHORS)
    rebuilt = [
        {
            "char_key": "角色C",
            "desc": "连帽衫男生",
            "ref_frame": "ep1_s1_1.521.jpg",
        }
    ]
    client = _RecordingClient([rebuilt])

    assert char_anchors.build_anchors(_frames(), client, video_id=7, force=True) == rebuilt
    assert len(client.calls) == 1


def test_build_anchors_replaces_invented_ref_frame(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _RecordingClient(
        [
            [
                {
                    "char_key": "角色A",
                    "desc": "戴眼镜女生，棕色毛衣",
                    "ref_frame": "ep9_s9_9.9.jpg",
                    "bbox": [0.2, 0.2, 0.4, 0.4],
                }
            ]
        ]
    )

    anchors = char_anchors.build_anchors(_frames(), client, video_id=7)

    assert anchors[0]["ref_frame"] == FRAME_NAMES[0]
    # bbox 属于虚构帧，不能套到回退帧上裁错人
    assert "bbox" not in anchors[0]


def test_build_anchors_raises_without_frames(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with pytest.raises(char_anchors.AnchorBuildError):
        char_anchors.build_anchors([], _RecordingClient([]), video_id=7)


# ---------- bbox 单人裁剪 ----------


def _write_solid_frame(
    tmp_path: Path, video_id, name: str, size: tuple[int, int] = (100, 100)
) -> Path:
    path = tmp_path / "work" / str(video_id) / "frames" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (180, 60, 70)).save(path, format="JPEG")
    return path


def test_anchor_item_clips_out_of_range_bbox_to_frame() -> None:
    item = char_anchors.AnchorItem(
        char_key="角色A",
        desc="短发女生",
        ref_frame="ep1_s1_0.3.jpg",
        bbox=[0.9, 0.1, 0.5, 0.5],
    )

    assert item.bbox == pytest.approx([0.9, 0.1, 0.1, 0.5])


@pytest.mark.parametrize(
    "bbox",
    [
        [0.1, 0.1, 0.01, 0.4],
        [0.1, 0.1, 0.4, 0.01],
        [0, 0, 0, 0],
        [0.1, 0.1],
        "bad",
        [float("nan"), 0.1, 0.4, 0.4],
    ],
)
def test_anchor_item_drops_invalid_bbox(bbox) -> None:
    item = char_anchors.AnchorItem(
        char_key="角色A",
        desc="短发女生",
        ref_frame="ep1_s1_0.3.jpg",
        bbox=bbox,
    )

    assert item.bbox is None


def test_build_anchors_crops_bbox_reference_frame(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_solid_frame(tmp_path, 7, FRAME_NAMES[0])
    client = _RecordingClient(
        [
            [
                {
                    "char_key": "角色C",
                    "desc": "深棕色短发男生",
                    "ref_frame": FRAME_NAMES[0],
                    "bbox": [0.2, 0.2, 0.4, 0.4],
                }
            ]
        ]
    )

    anchors = char_anchors.build_anchors(_frames(), client, video_id=7, ep=2)

    assert anchors[0]["ref_frame"] == "anchor_C_ep2.jpg"
    assert "bbox" not in anchors[0]
    crop = tmp_path / "work" / "7" / "frames" / "anchor_C_ep2.jpg"
    assert crop.is_file()
    with Image.open(crop) as image:
        width, height = image.size
    # 外扩 padding 后的单人区域应明显小于 100x100 的原帧
    assert 40 < width < 100
    assert 40 < height < 100

    payload = json.loads(
        (tmp_path / "work" / "7" / char_anchors.ANCHOR_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert payload["anchors"][0]["ref_frame"] == "anchor_C_ep2.jpg"

    # 注册表只透传文件名，必须仍能在后续集定位到裁剪图
    registry = char_anchors.registry_path(1)
    char_anchors.merge_into_registry(registry, anchors, 7, 2)
    known = char_anchors.load_known_characters(registry)
    assert known[0]["appearances"][0]["ref_frame"] == "anchor_C_ep2.jpg"
    resolved = char_anchors.resolve_known_frames(known)
    assert resolved[0][2] is not None
    assert resolved[0][2][0] == "anchor_C_ep2.jpg"


def test_build_anchors_keeps_original_frame_for_invalid_bbox(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_solid_frame(tmp_path, 7, FRAME_NAMES[0])
    client = _RecordingClient(
        [
            [
                {
                    "char_key": "角色A",
                    "desc": "长发眼镜女生",
                    "ref_frame": FRAME_NAMES[0],
                    "bbox": [0.2, 0.2, 0.01, 0.01],
                }
            ]
        ]
    )

    anchors = char_anchors.build_anchors(_frames(), client, video_id=7, ep=1)

    assert anchors[0]["ref_frame"] == FRAME_NAMES[0]
    assert not (tmp_path / "work" / "7" / "frames" / "anchor_A_ep1.jpg").exists()


def test_build_anchors_falls_back_when_crop_fails(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    # 只有 data URL、磁盘上没有源帧：裁剪失败不能影响锚点返回
    client = _RecordingClient(
        [
            [
                {
                    "char_key": "角色A",
                    "desc": "长发眼镜女生",
                    "ref_frame": FRAME_NAMES[0],
                    "bbox": [0.2, 0.2, 0.4, 0.4],
                }
            ]
        ]
    )

    anchors = char_anchors.build_anchors(_frames(), client, video_id=7, ep=1)

    assert anchors[0]["ref_frame"] == FRAME_NAMES[0]
    assert not (tmp_path / "work" / "7" / "frames" / "anchor_A_ep1.jpg").exists()


def test_build_anchors_without_bbox_keeps_original_frame(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_solid_frame(tmp_path, 7, FRAME_NAMES[0])
    client = _RecordingClient([ANCHORS])

    anchors = char_anchors.build_anchors(_frames(), client, video_id=7, ep=1)

    assert anchors == ANCHORS
    assert not (tmp_path / "work" / "7" / "frames" / "anchor_A_ep1.jpg").exists()


def test_anchor_prompt_requests_single_character_frame_and_bbox() -> None:
    messages = prompts.build_anchor_messages(_frames(), 1)

    text = json.dumps(messages, ensure_ascii=False)
    assert "只有该角色一人出现的帧" in text
    assert "bbox" in text
    assert "[x,y,w,h]" in text
    assert "同框其他人" in text


# ---------- L1 prompt 注入 ----------


def test_l1_messages_without_anchors_keep_legacy_structure() -> None:
    frames = [(FRAME_NAMES[0], "data:image/jpeg;base64,AAAA")]
    messages = prompts.build_l1_messages(_scene(), frames, ep=1)
    user = messages[1]["content"]

    assert [part["type"] for part in user] == ["text", "text", "image_url", "text"]
    assert "角色锚点库" not in json.dumps(user, ensure_ascii=False)


def test_l1_messages_isolate_anchor_reference_frames() -> None:
    frames = [(FRAME_NAMES[0], "data:image/jpeg;base64,AAAA")]
    anchor_frames = [
        (anchor["ref_frame"], "data:image/jpeg;base64,BBBB") for anchor in ANCHORS
    ]
    messages = prompts.build_l1_messages(
        _scene(),
        frames,
        ep=1,
        anchors=ANCHORS,
        anchor_frames=anchor_frames,
    )

    # 参照图必须独立成消息且排在场景消息之前，避免模型把首集宽景当本场景证据
    assert [message["role"] for message in messages] == ["system", "user", "user"]
    ref_user = messages[1]["content"]
    scene_user = messages[2]["content"]
    ref_text = "\n".join(
        part.get("text", "") for part in ref_user if part.get("type") == "text"
    )
    scene_text = json.dumps(scene_user, ensure_ascii=False)

    assert "不是本场景的内容" in ref_text
    assert "角色A = 长发眼镜女生，棕色毛衣" in ref_text
    assert "角色B = 卷发男生，深蓝棒球服" in ref_text
    assert "参照帧：ep1_s1_0.304.jpg" in ref_text
    assert "[参照图]" in ref_text
    ref_image_count = sum(1 for part in ref_user if part.get("type") == "image_url")
    assert ref_image_count == len(anchor_frames)

    # 场景消息只含本场景帧，且不再重复锚点文字或参照图
    assert "锚点参照帧" not in scene_text
    assert "角色A = " not in scene_text
    scene_image_count = sum(1 for part in scene_user if part.get("type") == "image_url")
    assert scene_image_count == len(frames)


def test_l1_messages_cap_anchor_images_at_three() -> None:
    anchors = [
        {"char_key": f"角色{key}", "desc": f"人物{key}", "ref_frame": f"f{key}.jpg"}
        for key in "ABCD"
    ]
    anchor_frames = [(anchor["ref_frame"], "data:image/jpeg;base64,CCCC") for anchor in anchors]
    frames = [(FRAME_NAMES[0], "data:image/jpeg;base64,AAAA")]

    messages = prompts.build_l1_messages(
        _scene(),
        frames,
        ep=1,
        anchors=anchors,
        anchor_frames=anchor_frames,
    )
    ref_user = messages[1]["content"]
    scene_user = messages[2]["content"]

    ref_image_count = sum(1 for part in ref_user if part.get("type") == "image_url")
    scene_image_count = sum(1 for part in scene_user if part.get("type") == "image_url")
    assert ref_image_count == prompts.MAX_ANCHOR_IMAGES
    assert scene_image_count == len(frames)
    # 超出封顶的第 4 名角色仍以纯文本锚点保留身份信息
    assert "角色D = 人物D" in json.dumps(scene_user, ensure_ascii=False)


def test_l1_messages_fall_back_to_text_anchors_without_reference_images() -> None:
    frames = [(FRAME_NAMES[0], "data:image/jpeg;base64,AAAA")]

    messages = prompts.build_l1_messages(
        _scene(),
        frames,
        ep=1,
        anchors=ANCHORS,
    )

    # 无参照图可用时不应产生空的参照消息，身份信息回落到场景消息文本
    assert [message["role"] for message in messages] == ["system", "user"]
    scene_text = json.dumps(messages[1]["content"], ensure_ascii=False)
    assert "角色锚点库" in scene_text
    assert "角色A = 长发眼镜女生，棕色毛衣" in scene_text
    assert "角色B = 卷发男生，深蓝棒球服" in scene_text
    assert "不是本场景的内容" not in scene_text
    image_count = sum(
        1 for part in messages[1]["content"] if part.get("type") == "image_url"
    )
    assert image_count == len(frames)


def test_l1_system_embeds_anchor_and_frame_attribution_rules() -> None:
    for phrase in (
        "优先用锚点库中的角色键命名",
        "不要新起描述性称呼",
        "与锚点库中任何角色都无法确认匹配",
        "禁止起新称呼",
        "review=true",
        "多帧观察时逐帧归因",
        "多帧观察必须逐帧写",
        "不要把某一帧的观察泛化为全部帧",
        "服装显著变化导致无法确认同一人",
        "换装不改 char_key",
        "即使服装完全不同也必须写原角色键",
        "who 只能列出本场景帧中实际出现的人物",
        "第一帧（时间最早的帧）的描述必须与该帧实际内容一致",
        "不要与参照图混淆",
        "不是本场景内容",
    ):
        assert phrase in prompts.L1_SYSTEM


# ---------- run_l1 与编排 ----------


def test_run_l1_passes_anchors_and_reference_frames(tmp_path: Path) -> None:
    for name in FRAME_NAMES:
        (tmp_path / name).write_bytes(b"fake-jpeg")
    episode = _episode([_scene(frames=[FRAME_NAMES[0]])])
    client = _RecordingClient([_scene_card()])

    outcome = l1_scene.run_l1(
        episode,
        client=client,
        video_id=7,
        frames_dir=tmp_path,
        anchors=ANCHORS,
    )

    assert outcome.skipped is False
    assert len(outcome.cards) == 1
    assert len(client.calls) == 1
    messages = client.calls[0][0]
    assert [message["role"] for message in messages] == ["system", "user", "user"]
    ref_user = messages[1]["content"]
    scene_user = messages[2]["content"]
    ref_text = json.dumps(ref_user, ensure_ascii=False)
    scene_text = json.dumps(scene_user, ensure_ascii=False)

    assert "不是本场景的内容" in ref_text
    assert "角色A = 长发眼镜女生，棕色毛衣" in ref_text
    assert "锚点参照帧" not in scene_text
    ref_image_count = sum(1 for part in ref_user if part.get("type") == "image_url")
    scene_image_count = sum(1 for part in scene_user if part.get("type") == "image_url")
    assert ref_image_count == len(ANCHORS)
    assert scene_image_count == 1


def test_run_l1_degrades_to_text_anchors_when_reference_frames_missing(
    tmp_path: Path,
) -> None:
    scene_frame = "ep1_s2_4.021.jpg"
    (tmp_path / scene_frame).write_bytes(b"fake-jpeg")
    episode = _episode([_scene(frames=[scene_frame])])
    client = _RecordingClient([_scene_card()])

    outcome = l1_scene.run_l1(
        episode,
        client=client,
        video_id=7,
        frames_dir=tmp_path,
        anchors=ANCHORS,
    )

    assert outcome.skipped is False
    assert len(outcome.cards) == 1
    assert any("纯文本锚点" in warning for warning in outcome.warnings)
    messages = client.calls[0][0]
    # 参照帧全部缺失时不产生独立参照消息，锚点文字仍在场景消息内
    assert [message["role"] for message in messages] == ["system", "user"]
    scene_text = json.dumps(messages[1]["content"], ensure_ascii=False)
    assert "角色A = 长发眼镜女生，棕色毛衣" in scene_text
    assert "不是本场景的内容" not in scene_text


def test_anchor_build_failure_degrades_l1_instead_of_blocking(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    work_dir = tmp_path / "work" / "7"
    frames_dir = work_dir / "frames"
    frames_dir.mkdir(parents=True)
    (frames_dir / FRAME_NAMES[0]).write_bytes(b"fake-jpeg")
    (work_dir / "episodes.json").write_text(
        json.dumps(_episode([_scene(frames=[FRAME_NAMES[0]])]), ensure_ascii=False),
        encoding="utf-8",
    )

    class _FakeClient:
        def __init__(self, cfg, **kwargs) -> None:
            self.layer = getattr(cfg, "layer", "")

        def chat_json(self, messages, model, temperature=0.0, **kwargs):
            if model is char_anchors.AnchorLibrary:
                raise ProviderError("视觉端点不可用")
            if model is SceneCard:
                return _scene_card()
            raise AssertionError(f"未知卡片类型：{model}")

    monkeypatch.setattr(
        analyze_mod, "resolve_layer", lambda _db, layer: SimpleNamespace(layer=layer)
    )
    monkeypatch.setattr(analyze_mod, "LLMClient", _FakeClient)
    monkeypatch.setattr(analyze_mod, "run_l2", lambda *_args, **_kwargs: None)

    layer = analyze_mod.analyze_episode_layers(
        SimpleNamespace(id=7, title="", meta_json={}), None
    )

    assert len(layer["l1_outcome"].cards) == 1
    assert layer["errors"] == []
    assert any("角色锚点库构建失败" in warning for warning in layer["warnings"])


def test_prune_registry_drops_stale_project_videos(tmp_path: Path) -> None:
    path = tmp_path / "project_1" / "char_anchors.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "project_id": 1,
                "characters": [
                    {
                        "char_key": "角色A",
                        "desc": "旧剧胖子",
                        "appearances": [
                            {"video_id": 1, "ep_no": 1, "ref_frame": "old.jpg"},
                            {"video_id": 11, "ep_no": 1, "ref_frame": "new.jpg"},
                        ],
                        "states": [
                            {
                                "video_id": 1,
                                "ep_no": 1,
                                "ref_frame": "old.jpg",
                                "desc": "旧剧胖子造型",
                            },
                            {
                                "video_id": 11,
                                "ep_no": 1,
                                "ref_frame": "new.jpg",
                                "desc": "新剧牛仔造型",
                            },
                        ],
                    },
                    {
                        "char_key": "角色B",
                        "desc": "旧剧角色",
                        "appearances": [
                            {"video_id": 2, "ep_no": 2, "ref_frame": "old2.jpg"}
                        ],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    registry = char_anchors.prune_registry_to_videos(path, {11})

    assert [item["char_key"] for item in registry["characters"]] == ["角色A"]
    entry = registry["characters"][0]
    assert [item["video_id"] for item in entry["appearances"]] == [11]
    assert [item["video_id"] for item in entry["states"]] == [11]
    assert entry["desc"] == "新剧牛仔造型"


def test_anchor_cache_invalidated_when_known_context_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    char_anchors._write_anchors(
        char_anchors.anchor_path(7), 7, 1, [ANCHORS[0]], known_signature="sig-a"
    )

    # 无签名要求时保持旧行为；传入不同项目上下文签名必须重建。
    assert char_anchors.load_cached_anchors(7) is not None
    assert (
        char_anchors.load_cached_anchors(7, expected_signature="sig-a") is not None
    )
    assert char_anchors.load_cached_anchors(7, expected_signature="sig-b") is None
