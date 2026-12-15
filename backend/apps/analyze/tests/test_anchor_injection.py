"""跨集角色键稳定性：跨场景采样、项目注册表注入与降级告警。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p2_analyze import analyze as analyze_mod
from apps.analyze.pipeline.p2_analyze import char_anchors, l1_scene
from apps.analyze.pipeline.p2_analyze.schemas import EvidenceRef, OnScreenText, SceneCard
from core.config import settings


class _RecordingClient:
    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[list[dict], type]] = []

    def chat_json(self, messages, model, temperature=0.0, **kwargs):
        self.calls.append((messages, model))
        return self.responses.pop(0)


def _data_urls(content: list[dict]) -> list[dict]:
    return [part for part in content if part.get("type") == "image_url"]


def _text(content: list[dict]) -> str:
    return "\n".join(
        part.get("text", "") for part in content if part.get("type") == "text"
    )


def _scene_card(scene_id: str, frame: str) -> SceneCard:
    return SceneCard(
        scene_id=scene_id,
        who=["角色A"],
        location="室内",
        physical_action="人物看向镜头",
        emotion=["平静"],
        wardrobe_props=["外套"],
        shot_type="中景",
        on_screen_text=OnScreenText(),
        review=False,
        evidence=EvidenceRef(ep=1, t=(0.0, 4.0), frames=[frame]),
    )


def _write_frames(root: Path, video_id, names: list[str]) -> None:
    frames_dir = root / "work" / str(video_id) / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        (frames_dir / name).write_bytes(b"fake-jpeg")


# ---------- 跨场景采样 ----------


def test_anchor_extraction_samples_frames_across_all_scenes(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    scene_frames = [
        [f"ep1_s{index}_0.jpg", f"ep1_s{index}_1.jpg"] for index in range(1, 6)
    ]
    _write_frames(tmp_path, 7, [name for pair in scene_frames for name in pair])
    episode = {
        "ep": 1,
        "scenes": [
            {"id": f"EP1-S{index}", "frames": frames}
            for index, frames in enumerate(scene_frames, start=1)
        ],
    }
    client = _RecordingClient(
        [[{"char_key": "角色A", "desc": "短发女生", "ref_frame": "ep1_s1_0.jpg"}]]
    )

    episode_anchors, l1_anchors = analyze_mod._build_l1_anchors(
        episode,
        client=client,
        video_id=7,
        ep=1,
        warnings=[],
    )

    content = client.calls[0][0][1]["content"]
    text = _text(content)
    image_count = len(_data_urls(content))
    # 5 个场景首帧 + 前 3 个场景的第二帧，总量封顶 8
    assert image_count == 8
    for index in range(1, 6):
        assert f"ep1_s{index}_0.jpg" in text
    for index in range(1, 4):
        assert f"ep1_s{index}_1.jpg" in text
    assert episode_anchors == l1_anchors
    assert episode_anchors[0]["char_key"] == "角色A"


# ---------- 项目注册表注入 ----------


def test_project_registry_anchors_injected_with_episode_priority(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_frames(tmp_path, 1, ["ep1_s1_a.jpg"])
    _write_frames(tmp_path, 2, ["ep1_s1_b.jpg"])
    _write_frames(tmp_path, 7, ["ep1_s1_local.jpg"])
    registry = char_anchors.registry_path(1)
    char_anchors.merge_into_registry(
        registry,
        [{"char_key": "角色A", "desc": "注册表里的A", "ref_frame": "ep1_s1_a.jpg"}],
        1,
        1,
    )
    char_anchors.merge_into_registry(
        registry,
        [{"char_key": "角色B", "desc": "注册表里的B", "ref_frame": "ep1_s1_b.jpg"}],
        2,
        2,
    )
    known = char_anchors.load_known_characters(registry)
    episode = {
        "ep": 1,
        "scenes": [{"id": "EP1-S1", "frames": ["ep1_s1_local.jpg"]}],
    }
    client = _RecordingClient(
        [
            [
                {
                    "char_key": "角色A",
                    "desc": "本集画面里的A",
                    "ref_frame": "ep1_s1_local.jpg",
                }
            ]
        ]
    )

    episode_anchors, l1_anchors = analyze_mod._build_l1_anchors(
        episode,
        client=client,
        video_id=7,
        ep=1,
        warnings=[],
        known_characters=known,
    )

    # 项目注册表只累积本集锚点，不能把历史参照帧挂到当前集
    assert [item["char_key"] for item in episode_anchors] == ["角色A"]
    assert [item["char_key"] for item in l1_anchors] == ["角色A", "角色B"]
    # 同键时本集描述与参照帧优先
    assert l1_anchors[0]["desc"] == "本集画面里的A"
    assert l1_anchors[0]["ref_frame"] == "ep1_s1_local.jpg"
    assert l1_anchors[1]["ref_video_id"] == 2
    assert l1_anchors[1]["ref_frame"] == "ep1_s1_b.jpg"

    # run_l1 能同时加载本集参照帧与注册表角色的跨视频参照帧
    l1_client = _RecordingClient([_scene_card("EP1-S1", "ep1_s1_local.jpg")])
    outcome = l1_scene.run_l1(
        episode,
        client=l1_client,
        video_id=7,
        anchors=l1_anchors,
    )
    assert outcome.skipped is False
    messages = l1_client.calls[0][0]
    assert [message["role"] for message in messages] == ["system", "user", "user"]
    ref_text = _text(messages[1]["content"])
    assert "角色A = 本集画面里的A" in ref_text
    assert "角色B = 注册表里的B" in ref_text
    assert len(_data_urls(messages[1]["content"])) == 2


def test_legacy_registry_without_appearances_keeps_text_anchor(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_frames(tmp_path, 3, ["legacy_ref.jpg"])
    path = char_anchors.registry_path(1)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "project_id": 1,
                "characters": [
                    {
                        "char_key": "角色A",
                        "desc": "旧格式A",
                        "video_id": 3,
                        "ep_no": 1,
                        "ref_frame": "legacy_ref.jpg",
                    },
                    {"char_key": "角色B", "desc": "无来源B"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    known = char_anchors.load_known_characters(path)
    anchors = char_anchors.known_character_anchors(known)

    assert anchors[0]["ref_video_id"] == 3
    assert anchors[0]["ref_frame"] == "legacy_ref.jpg"
    # 无来源信息时只保留文字锚点
    assert anchors[1]["ref_frame"] == ""
    assert "ref_video_id" not in anchors[1]


# ---------- 缓存失效与降级告警 ----------


def test_empty_anchor_cache_rebuilds(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    cache = tmp_path / "work" / "7" / char_anchors.ANCHOR_FILENAME
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps({"video_id": 7, "ep": 1, "anchors": []}), encoding="utf-8"
    )
    client = _RecordingClient(
        [[{"char_key": "角色A", "desc": "短发女生", "ref_frame": "ep1_s1_0.jpg"}]]
    )

    anchors = char_anchors.build_anchors(
        [("ep1_s1_0.jpg", "data:image/jpeg;base64,AAAA")], client, video_id=7
    )

    assert [item["char_key"] for item in anchors] == ["角色A"]
    assert len(client.calls) == 1


def test_empty_anchor_library_warning_written_to_l1_json(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    frame = "ep1_s1_0.jpg"
    work_dir = tmp_path / "work" / "7"
    _write_frames(tmp_path, 7, [frame])
    (work_dir / "episodes.json").write_text(
        json.dumps(
            {
                "ep": 1,
                "coverage_level": "low",
                "subtitle_sources": [],
                "scenes": [{"id": "EP1-S1", "frames": [frame]}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class _EmptyAnchorClient:
        def __init__(self, cfg, **kwargs) -> None:
            pass

        def chat_json(self, messages, model, temperature=0.0, **kwargs):
            if model is char_anchors.AnchorLibrary:
                return []
            if model is SceneCard:
                return _scene_card("EP1-S1", frame)
            raise AssertionError(f"未知卡片类型：{model}")

    monkeypatch.setattr(
        analyze_mod, "resolve_layer", lambda _db, layer: SimpleNamespace(layer=layer)
    )
    monkeypatch.setattr(analyze_mod, "LLMClient", _EmptyAnchorClient)
    monkeypatch.setattr(analyze_mod, "run_l2", lambda *_args, **_kwargs: None)

    layer = analyze_mod.analyze_episode_layers(
        SimpleNamespace(id=7, title="", meta_json={}), None
    )

    payload = json.loads(
        (work_dir / "cards" / "l1.json").read_text(encoding="utf-8")
    )
    assert "本集锚点库为空，who 可能退化为别名" in payload["warnings"]
    assert "本集锚点库为空，who 可能退化为别名" in layer["warnings"]
    assert layer["anchors"] is None
    assert layer["l1_anchors"] is None
