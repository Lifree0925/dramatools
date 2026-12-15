"""S3/S4 采样与 S5 提示瘦身的本地单测：不真调 ffmpeg、模型或网络。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p1_preprocess import frames
from apps.analyze.pipeline.p1_preprocess import preprocess as preprocess_mod
from apps.analyze.pipeline.p2_analyze import analyze as analyze_mod
from apps.analyze.pipeline.p2_analyze import l1_scene, prompts

FAKE_SHOWINFO = """
[Parsed_showinfo_3 @ 0x55] n:   0 pts:      0 pts_time:0.000 pos: 1 fmt:yuv420p
[Parsed_showinfo_3 @ 0x55] n:   1 pts:  62500 pts_time:2.500 pos: 2 fmt:yuv420p
[Parsed_showinfo_3 @ 0x55] n:   2 pts:  62500 pts_time:2.500 pos: 2 fmt:yuv420p
[Parsed_showinfo_3 @ 0x55] n:   3 pts: 150000 pts_time:6.000 pos: 3 fmt:yuv420p
"""


# ---------- I 帧骨架 ----------


def test_parse_showinfo_pts_dedupes_and_sorts() -> None:
    assert frames._parse_showinfo_pts(FAKE_SHOWINFO) == [0.0, 2.5, 6.0]
    assert frames._parse_showinfo_pts("no pts here") == []
    assert frames._parse_showinfo_pts("") == []


def test_i_frame_timestamps_uses_nokey_skip_and_parses_stderr(monkeypatch) -> None:
    seen: dict[str, list[str]] = {}

    def fake_run(command, **_kwargs):
        seen["command"] = list(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr=FAKE_SHOWINFO)

    monkeypatch.setattr(frames, "run_hidden", fake_run)
    result = frames.i_frame_timestamps("video.mp4", ffmpeg="/usr/bin/ffmpeg")

    assert result == [0.0, 2.5, 6.0]
    assert seen["command"][:2] == ["/usr/bin/ffmpeg", "-hide_banner"]
    assert "nokey" in seen["command"]
    assert "showinfo" in seen["command"]


def test_i_frame_timestamps_returns_empty_on_ffmpeg_failure(monkeypatch) -> None:
    monkeypatch.setattr(
        frames,
        "run_hidden",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 1, stdout="", stderr="boom"
        ),
    )
    assert frames.i_frame_timestamps("video.mp4", ffmpeg="ffmpeg") == []


def test_i_frame_timestamps_returns_empty_on_timeout(monkeypatch) -> None:
    def fake_run(command, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=command, timeout=1)

    monkeypatch.setattr(frames, "run_hidden", fake_run)
    assert frames.i_frame_timestamps("video.mp4", ffmpeg="ffmpeg", timeout=1) == []


# ---------- plan_frames 的 I 帧优先 ----------


def test_plan_frames_prefers_first_last_i_frames() -> None:
    plans = frames.plan_frames(
        [{"start": 0.0, "end": 10.0}], i_times=[4.0, 1.0, 9.0, 2.0, 6.0]
    )

    # 首尾候选必选，中间按索引均匀补到 4 帧后按时间排序。
    assert [plan["time"] for plan in plans] == [1.0, 2.0, 6.0, 9.0]
    assert [plan["filename"] for plan in plans] == [
        "ep1_s1_1.jpg",
        "ep1_s1_2.jpg",
        "ep1_s1_6.jpg",
        "ep1_s1_9.jpg",
    ]


def test_plan_frames_fills_short_i_frame_candidates_with_uniform_moments() -> None:
    plans = frames.plan_frames(
        [{"start": 0.0, "end": 10.0}], i_times=[1.0, 2.0]
    )

    assert [plan["time"] for plan in plans] == [0.0, 1.0, 2.0, 4.4]


def test_plan_frames_falls_back_to_uniform_without_candidates() -> None:
    scenes = [{"start": 0.0, "end": 10.0}]
    baseline = frames.plan_frames(scenes)

    assert frames.plan_frames(scenes, i_times=None) == baseline
    assert frames.plan_frames(scenes, i_times=[]) == baseline
    # 场景边界外的 I 帧（含起点和结尾余量位置）不能算候选。
    assert frames.plan_frames(scenes, i_times=[0.0, 0.05, 9.75, 9.9]) == baseline
    assert [plan["time"] for plan in baseline] == [0.0, 4.4, 5.6, 9.75]


def test_plan_frames_selects_per_scene_i_frames() -> None:
    plans = frames.plan_frames(
        [{"start": 0.0, "end": 10.0}, {"start": 10.0, "end": 20.0}],
        low_subtitle=True,
        i_times=[1.0, 2.0, 4.0, 6.0, 9.0, 12.0, 15.0, 18.0, 19.0],
    )

    first = [plan["time"] for plan in plans if plan["scene_index"] == 1]
    second = [plan["time"] for plan in plans if plan["scene_index"] == 2]
    assert first == [1.0, 2.0, 4.0, 6.0, 9.0]
    # 5 帧目标：候选 12/15/18/19 全选后仍差 1 帧，用均匀采样的 11 秒补齐。
    assert second == [11.0, 12.0, 15.0, 18.0, 19.0]


# ---------- 开场联系表规划/抽取 ----------


def test_plan_hook_sheet_uses_opening_three_seconds() -> None:
    plan = frames.plan_hook_sheet({"start": 0.0, "end": 10.0})

    assert plan is not None
    assert plan["scene_id"] == "EP1-S1"
    assert plan["time"] == 0.0
    assert plan["span"] == 3.0
    assert plan["filename"] == "ep1_hook_sheet.jpg"
    assert plan["kind"] == "hook_sheet"


def test_plan_hook_sheet_truncates_at_scene_end_and_accepts_episode() -> None:
    plan = frames.plan_hook_sheet(
        {"id": "EP3-S4", "start": 5.0, "end": 7.0}, episode=3
    )

    assert plan is not None
    assert plan["scene_id"] == "EP3-S4"
    assert plan["time"] == 5.0
    assert plan["span"] == 1.75  # min(7 - 0.25, 5 + 3) - 5
    assert plan["filename"] == "ep3_hook_sheet.jpg"


def test_plan_hook_sheet_returns_none_for_too_short_opening() -> None:
    assert frames.plan_hook_sheet({"start": 0.0, "end": 1.2}) is None
    assert frames.plan_hook_sheet({"start": 0.0, "end": 0.5}) is None


def test_extract_hook_sheet_builds_single_tile_command(monkeypatch, tmp_path: Path) -> None:
    seen: dict[str, list[str]] = {}

    def fake_run(command, **_kwargs):
        seen["command"] = list(command)
        Path(command[-1]).write_bytes(b"jpeg")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(frames, "run_hidden", fake_run)
    plan = {"time": 0.0, "span": 3.0, "filename": "ep1_hook_sheet.jpg"}

    ok, reason = frames.extract_hook_sheet(
        "video.mp4", plan, tmp_path, ffmpeg="/usr/bin/ffmpeg"
    )

    assert ok is True
    assert reason == ""
    command = seen["command"]
    vf = command[command.index("-vf") + 1]
    assert "fps=9/3.000" in vf
    assert "select='lt(n,9)'" in vf
    assert "tile=3x3" in vf
    assert command[command.index("-t") + 1] == "3.000"
    assert (tmp_path / "ep1_hook_sheet.jpg").is_file()


def test_extract_hook_sheet_treats_empty_output_as_failure(monkeypatch, tmp_path: Path) -> None:
    def fake_run(command, **_kwargs):
        Path(command[-1]).write_bytes(b"")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(frames, "run_hidden", fake_run)
    plan = {"time": 0.0, "span": 3.0, "filename": "ep1_hook_sheet.jpg"}

    ok, reason = frames.extract_hook_sheet(
        "video.mp4", plan, tmp_path, ffmpeg="ffmpeg"
    )

    assert ok is False
    assert "空文件" in reason


# ---------- L1 帧选择与提示 ----------


def test_select_l1_frames_includes_hook_sheet_with_first_and_last() -> None:
    scene = {
        "frames": [
            "ep1_s1_0.jpg",
            "ep1_s1_1.jpg",
            "ep1_s1_2.jpg",
            "ep1_s1_3.jpg",
            "ep1_s1_4.jpg",
            "ep1_hook_sheet.jpg",
        ]
    }

    selected = l1_scene._select_l1_frame_names(scene)

    assert selected == ["ep1_hook_sheet.jpg", "ep1_s1_0.jpg", "ep1_s1_4.jpg"]


def test_select_l1_frames_hook_sheet_with_single_ordinary_frame() -> None:
    scene = {"frames": ["ep1_s1_0.jpg", "ep1_hook_sheet.jpg"]}

    assert l1_scene._select_l1_frame_names(scene) == [
        "ep1_hook_sheet.jpg",
        "ep1_s1_0.jpg",
    ]


def test_select_l1_frames_without_hook_sheet_keeps_legacy_choice() -> None:
    scene = {"frames": [f"ep1_s1_{index}.jpg" for index in range(5)]}

    assert l1_scene._select_l1_frame_names(scene) == [
        "ep1_s1_0.jpg",
        "ep1_s1_2.jpg",
        "ep1_s1_4.jpg",
    ]


def test_anchor_sampling_skips_hook_sheet(tmp_path: Path) -> None:
    names = [
        "ep1_hook_sheet.jpg",
        "ep1_s1_0.jpg",
        "ep1_s1_1.jpg",
        "ep1_s1_2.jpg",
    ]
    for name in names:
        (tmp_path / name).write_bytes(b"fake-jpeg")
    scenes = [{"frames": names}]

    sampled = analyze_mod._collect_anchor_frames(scenes, tmp_path)

    assert sampled
    assert all("hook_sheet" not in name for name, _url in sampled)
    assert [name for name, _url in sampled] == ["ep1_s1_0.jpg", "ep1_s1_1.jpg"]


def test_build_l1_messages_annotates_hook_sheet() -> None:
    scene = {"id": "EP1-S1", "start": 0.0, "end": 5.0, "subtitle": []}
    loaded = [
        ("ep1_s1_0.jpg", "data:image/jpeg;base64,AAAA"),
        ("ep1_hook_sheet.jpg", "data:image/jpeg;base64,BBBB"),
    ]

    messages = prompts.build_l1_messages(scene, loaded, ep=1)

    text = messages[1]["content"][0]["text"]
    assert "帧 ep1_hook_sheet.jpg 是本集开场 3 秒的 3×3 联系表" in text
    assert "从左到右、从上到下" in text
    assert text.index("本次输入帧") < text.index("3×3 联系表")


def test_build_l1_messages_without_hook_sheet_has_no_sheet_note() -> None:
    scene = {"id": "EP1-S1", "start": 0.0, "end": 5.0, "subtitle": []}
    loaded = [("ep1_s1_0.jpg", "data:image/jpeg;base64,AAAA")]

    messages = prompts.build_l1_messages(scene, loaded, ep=1)

    assert "联系表" not in str(messages[1]["content"])


# ---------- preprocess 集成 ----------


def test_preprocess_passes_i_frames_and_appends_hook_sheet(monkeypatch, tmp_path: Path) -> None:
    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"fake")
    data_dir = tmp_path / "data"
    monkeypatch.setattr(preprocess_mod.settings, "data_dir", data_dir)

    monkeypatch.setattr(
        preprocess_mod,
        "detect_scenes",
        lambda *_args, **_kwargs: [
            {"start": 0.0, "end": 10.0},
            {"start": 10.0, "end": 20.0},
        ],
    )
    monkeypatch.setattr(
        preprocess_mod,
        "i_frame_timestamps",
        lambda *_args, **_kwargs: [1.0, 2.0, 4.0, 6.0, 9.0, 12.0],
    )

    def fake_extract(_video_path, plans, output_dir, **_kwargs):
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        written = []
        for plan in plans:
            (out / str(plan["filename"])).write_bytes(b"jpeg")
            written.append(plan)
        return written, []

    def fake_sheet(_video_path, plan, output_dir, **_kwargs):
        (Path(output_dir) / str(plan["filename"])).write_bytes(b"jpeg")
        return True, ""

    monkeypatch.setattr(preprocess_mod, "extract_frames", fake_extract)
    monkeypatch.setattr(preprocess_mod, "extract_hook_sheet", fake_sheet)
    monkeypatch.setattr(
        preprocess_mod,
        "transcribe",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            preprocess_mod.AsrConfigError("ASR 服务未配置 API Key")
        ),
    )

    frames_dir = data_dir / "work" / "42" / "frames"
    frames_dir.mkdir(parents=True)
    (frames_dir / "stale.jpg").write_bytes(b"old")

    video = SimpleNamespace(
        id=42,
        file_path=str(video_file),
        original_path=None,
        duration_s=20.0,
        source_type="local",
        source_url=None,
    )
    result = preprocess_mod.preprocess_video(video, force=True)

    first, second = result["scenes"]
    # I 帧候选直接决定首场景采样：1/2/4/6/9 秒。
    assert first["frames"][:5] == [
        "ep1_s1_1.jpg",
        "ep1_s1_2.jpg",
        "ep1_s1_4.jpg",
        "ep1_s1_6.jpg",
        "ep1_s1_9.jpg",
    ]
    assert first["frames"][-1] == "ep1_hook_sheet.jpg"
    assert "ep1_hook_sheet.jpg" not in second["frames"]
    assert (frames_dir / "ep1_hook_sheet.jpg").is_file()
    assert not (frames_dir / "stale.jpg").exists()
