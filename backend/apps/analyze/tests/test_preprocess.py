"""P1 预处理单元测试：不依赖真实 ffmpeg、网络与 videos 表。"""

from __future__ import annotations

import json
import subprocess
import sys
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p1_preprocess import asr as asr_mod
from apps.analyze.pipeline.p1_preprocess import cc_probe, coverage, frames, scenes
from apps.analyze.pipeline.p1_preprocess import preprocess as preprocess_mod
from core.services import secret_store

# ---------- 覆盖率 ----------


def test_coverage_merges_overlapping_intervals() -> None:
    segments = [
        {"start": 0.0, "end": 4.0, "text": "a"},
        {"start": 3.0, "end": 8.0, "text": "b"},
    ]
    assert coverage.covered_duration(segments, 10.0) == 8.0
    assert coverage.coverage_ratio(segments, 10.0) == 0.8
    assert coverage.classify_coverage(0.8) == ("mid", False)


def test_coverage_clips_to_video_duration() -> None:
    segments = [{"start": 8.0, "end": 20.0, "text": "tail"}]
    assert coverage.coverage_ratio(segments, 10.0) == pytest.approx(0.2)
    assert coverage.coverage_ratio([], 10.0) == 0.0
    assert coverage.coverage_ratio(segments, 0) == 0.0


@pytest.mark.parametrize(
    ("ratio", "expected"),
    [
        (1.0, ("high", False)),
        (0.9, ("high", False)),
        (0.8999, ("mid", False)),
        (0.6, ("mid", False)),
        (0.5999, ("low", True)),
        (0.0, ("low", True)),
    ],
)
def test_coverage_thresholds(ratio: float, expected: tuple[str, bool]) -> None:
    assert coverage.classify_coverage(ratio) == expected


# ---------- 场景切分 ----------

FAKE_SHOWINFO = """
[Parsed_showinfo_2 @ 0x55] n:   0 pts:  740740 pts_time:12.345 pos: 12345 fmt:yuv420p
[Parsed_showinfo_2 @ 0x55] n:   1 pts: 1890000 pts_time:31.500 pos: 54321 fmt:yuv420p
"""


def test_parse_scene_boundaries_from_showinfo() -> None:
    boundaries = scenes.parse_scene_boundaries(FAKE_SHOWINFO, 54.0)
    assert boundaries == [0.0, 12.345, 31.5, 54.0]


def test_parse_scene_boundaries_without_cuts_returns_single_scene() -> None:
    assert scenes.parse_scene_boundaries("no cuts here", 54.0) == [0.0, 54.0]


def test_normalize_scenes_keeps_three_to_eight_contiguous() -> None:
    boundaries = [0.0, 0.4, 4.0, 8.0, 12.0, 16.0, 20.0, 24.0, 28.0, 32.0, 36.0, 40.0, 44.0, 48.0, 52.0, 60.0]
    result = scenes.normalize_scenes(boundaries, 60.0)
    assert 3 <= len(result) <= 8
    assert result[0]["start"] == 0.0
    assert result[-1]["end"] == 60.0
    for left, right in pairwise(result):
        assert left["end"] == right["start"]


def test_detect_scenes_falls_back_to_single_scene_on_ffmpeg_failure(monkeypatch) -> None:
    def fake_run(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 1, stdout="", stderr="boom")

    monkeypatch.setattr(scenes, "run_ffmpeg", fake_run)
    result = scenes.detect_scenes("missing.mp4", duration=54.0, ffmpeg="ffmpeg")
    assert result == [{"start": 0.0, "end": 54.0}]


def test_detect_scenes_parses_successful_run(monkeypatch) -> None:
    def fake_run(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 0, stdout="", stderr=FAKE_SHOWINFO)

    monkeypatch.setattr(scenes, "run_ffmpeg", fake_run)
    result = scenes.detect_scenes("video.mp4", duration=54.0, ffmpeg="ffmpeg")
    assert 3 <= len(result) <= 8
    assert result[0]["start"] == 0.0
    assert result[-1]["end"] == 54.0


# ---------- 抽帧规划 ----------


def test_plan_frames_normal_has_four_per_scene() -> None:
    planned = frames.plan_frames(
        [{"start": 0.0, "end": 10.0}, {"start": 10.0, "end": 20.0}],
        episode=1,
    )
    assert len(planned) == 8
    assert planned[0]["filename"] == "ep1_s1_0.jpg"
    assert planned[4]["scene_id"] == "EP1-S2"
    assert all(str(item["filename"]).startswith("ep1_s") for item in planned)


def test_plan_frames_last_frame_stays_before_stream_end() -> None:
    planned = frames.plan_frames([{"start": 51.75, "end": 54.753}])
    assert len(planned) == 4
    assert max(float(item["time"]) for item in planned) <= 54.753 - frames.FRAME_END_MARGIN


def test_plan_frames_low_subtitle_has_five_per_scene() -> None:
    planned = frames.plan_frames(
        [{"start": 0.0, "end": 10.0}],
        episode=1,
        low_subtitle=True,
    )
    assert len(planned) == 5
    assert [item["time"] for item in planned] == [1.0, 3.0, 5.0, 7.0, 9.0]


def test_extract_frames_builds_ffmpeg_commands(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(command, **_kwargs):
        calls.append(list(command))
        Path(command[-1]).write_bytes(b"jpeg")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(frames.subprocess, "run", fake_run)
    planned = [
        {
            "scene_index": 1,
            "scene_id": "EP1-S1",
            "time": 1.5,
            "filename": "ep1_s1_1.5.jpg",
        }
    ]
    generated, warnings = frames.extract_frames(
        "input.mp4", planned, tmp_path, ffmpeg="/usr/bin/ffmpeg"
    )
    assert generated == planned
    assert warnings == []
    assert "-ss" in calls[0]
    assert "1.500" in calls[0]
    assert (tmp_path / "ep1_s1_1.5.jpg").is_file()


# ---------- CC 字幕解析 ----------


def test_parse_vtt_cleans_tags_and_merges_duplicate_cues() -> None:
    content = """WEBVTT

00:00:00.000 --> 00:00:02.500 align:start position:0%
<c>Hello</c>

00:00:02.500 --> 00:00:04.000
Hello

00:00:05.000 --> 00:00:07.250
<v Speaker>你好&nbsp;世界</v>
"""
    parsed = cc_probe.parse_vtt(content)
    assert parsed[0] == {"start": 0.0, "end": 4.0, "text": "Hello", "source": "cc"}
    assert parsed[1]["start"] == 5.0
    assert parsed[1]["end"] == 7.25
    assert parsed[1]["text"] == "你好 世界"


def test_probe_cc_skips_local_files() -> None:
    video = SimpleNamespace(source_type="local", source_url="https://example.com/v")
    assert cc_probe.probe_cc(video) is None


# ---------- 云端 ASR ----------


def _asr_config(api_key: str = "sk-test") -> asr_mod.AsrConfig:
    return asr_mod.AsrConfig(
        base_url="https://asr.example.com/v1",
        api_key=api_key,
        model_name="whisper-1",
    )


def test_asr_missing_api_key_raises_config_error(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"fake")
    with pytest.raises(asr_mod.AsrConfigError):
        asr_mod.transcribe(video, duration=10.0, config=_asr_config(api_key=""))


def test_asr_request_shape_and_response_parsing(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"fake-video-bytes")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.content
        return httpx.Response(
            200,
            json={
                "text": "你好",
                "segments": [
                    {"start": 0.123, "end": 2.456, "text": "你好"},
                    {"start": 2.456, "end": 3.0, "text": "世界"},
                ],
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = asr_mod.transcribe(
        video,
        duration=10.0,
        config=_asr_config(),
        client=client,
        ffmpeg="/nonexistent/ffmpeg",
    )

    assert seen["method"] == "POST"
    assert seen["path"] == "/v1/audio/transcriptions"
    assert seen["auth"] == "Bearer sk-test"
    body = seen["body"]
    assert b'name="model"' in body
    assert b"whisper-1" in body
    assert b"verbose_json" in body
    assert result == [
        {"start": 0.123, "end": 2.456, "text": "你好", "source": "asr"},
        {"start": 2.456, "end": 3.0, "text": "世界", "source": "asr"},
    ]


def test_asr_retries_on_server_error(monkeypatch, tmp_path: Path) -> None:
    video = tmp_path / "clip.mp3"
    video.write_bytes(b"fake-audio")
    calls = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json={"segments": [{"start": 0, "end": 1, "text": "ok"}]})

    monkeypatch.setattr(asr_mod.time, "sleep", lambda _seconds: None)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = asr_mod.transcribe(video, duration=10.0, config=_asr_config(), client=client)
    assert calls["count"] == 2
    assert result[0]["text"] == "ok"


@pytest.mark.parametrize("status", [401, 500])
def test_asr_http_errors_do_not_expose_response_body(
    monkeypatch, tmp_path: Path, status: int
) -> None:
    video = tmp_path / "clip.mp3"
    video.write_bytes(b"fake-audio")
    secret = "asr-secret-value"
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(status, text=f"echo {secret}")
        )
    )

    with pytest.raises(asr_mod.AsrRequestError) as error:
        asr_mod.transcribe(video, config=_asr_config(), client=client, retries=0)

    assert secret not in str(error.value)


def test_asr_config_falls_back_to_default_slot() -> None:
    secret_store.set_secret("settings/default", "default-key")
    row = SimpleNamespace(
        asr_base_url="",
        asr_api_key="",
        asr_model_name="",
        default_base_url="https://default.example.com/v1",
        default_api_key="",
        default_model_name="whisper-large",
    )

    class FakeDb:
        def get(self, _model, _pk):
            return row

    config = asr_mod.load_asr_config(FakeDb())
    assert config == asr_mod.AsrConfig(
        base_url="https://default.example.com/v1",
        api_key="default-key",
        model_name="whisper-large",
    )


def test_parse_transcription_falls_back_to_words() -> None:
    payload = {
        "words": [
            {"word": "Hello", "start": 0.1, "end": 0.4},
            {"word": " world", "start": 0.4, "end": 0.9},
        ]
    }
    parsed = asr_mod.parse_transcription(payload, duration=10.0)
    assert parsed == [
        {"start": 0.1, "end": 0.9, "text": "Hello world", "source": "asr"}
    ]


# ---------- 编排入口 ----------


class FakeVideo:
    id = 7
    source_type = "local"
    source_url = None
    duration_s = 9.0

    def __init__(self, path: str) -> None:
        self.file_path = path


def test_preprocess_assembles_episodes_and_writes_cache(monkeypatch, tmp_path: Path) -> None:
    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"fake")
    data_dir = tmp_path / "data"
    monkeypatch.setattr(preprocess_mod.settings, "data_dir", data_dir)

    def fake_extract(_video_path, plans, output_dir, **_kwargs):
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        written = []
        for plan in plans:
            (out / str(plan["filename"])).write_bytes(b"jpeg")
            written.append(plan)
        return written, []

    def fake_transcribe(*_args, **_kwargs):
        raise asr_mod.AsrConfigError("ASR 服务未配置 API Key，请先在设置页配置 ASR 服务")

    monkeypatch.setattr(
        preprocess_mod,
        "detect_scenes",
        lambda *_args, **_kwargs: [
            {"start": 0.0, "end": 4.0},
            {"start": 4.0, "end": 9.0},
        ],
    )
    monkeypatch.setattr(preprocess_mod, "extract_frames", fake_extract)
    monkeypatch.setattr(preprocess_mod, "transcribe", fake_transcribe)

    video = FakeVideo(str(video_file))
    result = preprocess_mod.preprocess_video(video, force=True)

    assert result["ep"] == 1
    assert result["video_id"] == 7
    assert result["coverage"] == 0.0
    assert result["coverage_level"] == "low"
    assert result["low_subtitle"] is True
    assert result["subtitle_sources"] == []
    assert result["asr_pending_review"] is False
    assert result["asr_missing"] is True
    assert [scene["id"] for scene in result["scenes"]] == ["EP1-S1", "EP1-S2"]
    assert all(len(scene["frames"]) == 5 for scene in result["scenes"])
    assert result["scenes"][0]["subtitle"] == []

    cache_path = data_dir / "work" / "7" / "episodes.json"
    assert cache_path.is_file()
    assert json.loads(cache_path.read_text(encoding="utf-8")) == result
    for name in result["scenes"][0]["frames"]:
        assert (data_dir / "work" / "7" / "frames" / name).is_file()

    # 缓存命中时不应再次切分或抽帧。
    monkeypatch.setattr(
        preprocess_mod,
        "detect_scenes",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("不应重跑")),
    )
    assert preprocess_mod.preprocess_video(video, force=False) == result
