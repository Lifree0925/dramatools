"""P1 预处理验收测试：真实 ffmpeg、隔离 data_dir、本地假 ASR 服务。

覆盖清单 A1-A4 / B5-B7 / C8a-d / C9 / D10-D11。所有产物写入 pytest
临时目录，不读写默认的 ~/.local/share/dramatools；ASR 只访问本机假服务。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p1_preprocess import asr as asr_mod
from apps.analyze.pipeline.p1_preprocess import cc_probe, coverage, frames, scenes
from apps.analyze.pipeline.p1_preprocess import preprocess as preprocess_mod
from core.database import Base
from core.models.settings import ModelSettings
from core.services import secret_store

SAMPLE_VIDEO = Path(
    "/mnt/hgfs/work/dramatools/AI真人短剧_冰球队长与书呆子女孩_54秒.mp4"
)
SAMPLE_DURATION = 54.753
# 优先系统 ffmpeg；binaries 随包二进制是开发机未装时的兜底
FFMPEG = Path(shutil.which("ffmpeg") or BACKEND_ROOT / "binaries" / "linux" / "ffmpeg")
SYSTEM_PYTHON = Path("/usr/bin/python3")

_skip_no_video = pytest.mark.skipif(
    not SAMPLE_VIDEO.is_file(), reason=f"示例视频不存在：{SAMPLE_VIDEO}"
)
_skip_no_pil = pytest.mark.skipif(
    not SYSTEM_PYTHON.is_file(), reason="系统 Python 不可用，无法用 PIL 验证 JPEG"
)


# ---------- 基础设施 ----------


@pytest.fixture(scope="session")
def flat_video(tmp_path_factory) -> Path:
    """用给定 lavfi 命令生成 10 秒纯色+正弦视频，作为无场景变化素材。"""
    path = tmp_path_factory.mktemp("media") / "flat.mp4"
    proc = subprocess.run(  # noqa: S603 - 固定路径的本地 ffmpeg，非外部输入
        [
            str(FFMPEG),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x240:d=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-shortest",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert path.is_file() and path.stat().st_size > 0
    return path


@pytest.fixture(scope="session")
def sample_work(tmp_path_factory) -> SimpleNamespace:
    """示例视频只切分/抽帧一次，供 A1/A3/A4 复用，避免重复跑 ffmpeg。"""
    detected = scenes.detect_scenes(SAMPLE_VIDEO, duration=SAMPLE_DURATION)
    plans = frames.plan_frames(detected, episode=1, low_subtitle=True)
    frames_dir = tmp_path_factory.mktemp("sample_frames")
    generated, warnings = frames.extract_frames(SAMPLE_VIDEO, plans, frames_dir)
    return SimpleNamespace(
        scenes=detected,
        plans=plans,
        generated=generated,
        warnings=warnings,
        frames_dir=frames_dir,
    )


class _AsrHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        server: _FakeAsrServer = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        server.requests.append(
            {
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": body,
            }
        )
        if self.path != "/v1/audio/transcriptions":
            self._send(404, b"not found")
            return
        if server.mode == "slow":
            time.sleep(5.0)
        if server.mode == "error500":
            self._send(500, b"boom")
            return
        payload = _payload_for_mode(server.mode)
        self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _send(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def log_message(self, *_args) -> None:
        return


def _payload_for_mode(mode: str) -> dict:
    if mode == "normal":
        return {
            "text": "你好世界",
            "segments": [
                {"start": 0.0, "end": 1.5, "text": "你好"},
                {"start": 1.5, "end": 3.25, "text": "世界"},
            ],
        }
    if mode == "empty":
        return {"text": "", "segments": []}
    if mode == "missing_segments":
        return {"text": ""}
    if mode == "text_only":
        return {"text": "整段台词", "segments": []}
    if mode == "full":
        return {
            "segments": [
                {"start": 0.0, "end": 9.5, "text": "完整"},
                {"start": 9.5, "end": 10.0, "text": "结束"},
            ]
        }
    raise AssertionError(f"未知假服务模式：{mode}")


class _FakeAsrServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, mode: str) -> None:
        super().__init__(address, handler)
        self.mode = mode
        self.requests: list[dict] = []


@pytest.fixture
def asr_server():
    """按需启动多个 127.0.0.1 临时端口假 ASR 服务，测试结束统一关闭。"""
    started: list[tuple[_FakeAsrServer, threading.Thread]] = []

    def factory(mode: str = "normal") -> _FakeAsrServer:
        server = _FakeAsrServer(("127.0.0.1", 0), _AsrHandler, mode)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        started.append((server, thread))
        return server

    yield factory

    for server, thread in started:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _asr_config(server: _FakeAsrServer, *, api_key: str = "sk-test") -> asr_mod.AsrConfig:
    port = server.server_address[1]
    return asr_mod.AsrConfig(
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key=api_key,
        model_name="whisper-1",
    )


def _fake_audio(tmp_path: Path) -> Path:
    """.wav 后缀避免触发 ffmpeg 音频提取，专注 HTTP 行为。"""
    path = tmp_path / "clip.wav"
    path.write_bytes(b"RIFF....WAVEfmt fake-audio")
    return path


def _settings_session(fields: dict | None = None):
    """内存 SQLite；fields=None 表示没有 settings 行。Key 写入凭证库。"""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    if fields is not None:
        fields = dict(fields)
        for column, secret_name in (
            ("default_api_key", "settings/default"),
            ("asr_api_key", "settings/asr"),
        ):
            value = str(fields.pop(column, "") or "").strip()
            if value:
                secret_store.set_secret(secret_name, value)
        session.add(ModelSettings(id=1, **fields))
        session.commit()
    return session


class FakeVideo:
    def __init__(
        self,
        video_id: int,
        path: str | Path,
        *,
        duration_s: float | None = None,
        source_type: str = "local",
    ) -> None:
        self.id = video_id
        self.file_path = str(path)
        self.original_path = None
        self.duration_s = duration_s
        self.source_type = source_type
        self.source_url = None


def _isolate_data_dir(monkeypatch, tmp_path: Path) -> Path:
    """同时设置 DT_DATA_DIR 环境变量并覆盖已实例化的 settings，双重隔离。"""
    data_dir = tmp_path / "dt_data"
    data_dir.mkdir()
    monkeypatch.setenv("DT_DATA_DIR", str(data_dir))
    monkeypatch.setattr(preprocess_mod.settings, "data_dir", data_dir)
    return data_dir


_PIL_CHECK = """
import json
import sys
from pathlib import Path
from PIL import Image

rows = []
for path in sorted(Path(sys.argv[1]).glob("*.jpg")):
    try:
        image = Image.open(path)
        image.load()
        rows.append(
            {
                "name": path.name,
                "format": image.format,
                "width": image.width,
                "height": image.height,
            }
        )
    except Exception as exc:  # noqa: BLE001 汇总后再断言
        rows.append({"name": path.name, "format": "ERROR", "error": str(exc)})
print(json.dumps(rows))
"""


def _pil_jpegs(directory: Path) -> list[dict]:
    proc = subprocess.run(  # noqa: S603 - 固定路径的系统 Python，非外部输入
        [str(SYSTEM_PYTHON), "-I", "-c", _PIL_CHECK, str(directory)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# ---------- A. 场景切分与抽帧 ----------


@_skip_no_video
def test_a1_sample_scenes_cover_duration_without_overlap(sample_work) -> None:
    detected = sample_work.scenes
    # 实测 8 段；上限由 normalize_scenes 限制为 8。
    assert len(detected) == 8
    assert detected[0]["start"] == 0.0
    assert detected[-1]["end"] == pytest.approx(SAMPLE_DURATION, abs=1e-3)

    for left, right in pairwise(detected):
        assert left["end"] == right["start"], "相邻场景必须首尾相接且无重叠"
        assert left["start"] < left["end"]

    assert sum(item["end"] - item["start"] for item in detected) == pytest.approx(
        SAMPLE_DURATION, abs=1e-3
    )
    assert all(
        0.0 <= item["start"] < item["end"] <= SAMPLE_DURATION + 1e-9
        for item in detected
    )


@_skip_no_video
def test_a2_flat_video_falls_back_to_single_scene(flat_video: Path) -> None:
    result = scenes.detect_scenes(flat_video)
    assert result == [{"start": 0.0, "end": 10.0}]


@_skip_no_video
@_skip_no_pil
def test_a3_frames_exist_and_are_valid_jpegs(sample_work) -> None:
    assert sample_work.warnings == []
    assert len(sample_work.generated) == len(sample_work.plans)

    per_scene = Counter(item["scene_index"] for item in sample_work.generated)
    assert set(per_scene) == set(range(1, len(sample_work.scenes) + 1))
    assert all(count == 5 for count in per_scene.values()), "低字幕场景每场 5 帧"

    normal_plans = frames.plan_frames(sample_work.scenes, episode=1, low_subtitle=False)
    normal_per_scene = Counter(item["scene_index"] for item in normal_plans)
    assert all(count == 4 for count in normal_per_scene.values()), "普通场景每场 4 帧"

    rows = _pil_jpegs(sample_work.frames_dir)
    assert len(rows) == len(sample_work.generated)
    for row in rows:
        assert row["format"] == "JPEG", row
        assert row["width"] > 0 and row["height"] > 0, row


@_skip_no_video
def test_a4_frame_filename_and_time_within_scene(sample_work) -> None:
    pattern = re.compile(r"^ep1_s(\d+)_([0-9]+(?:\.[0-9]+)?)\.jpg$")
    scene_by_index = {
        index + 1: scene for index, scene in enumerate(sample_work.scenes)
    }
    assert sample_work.generated, "没有生成任何帧"

    for plan in sample_work.generated:
        match = pattern.match(str(plan["filename"]))
        assert match, plan["filename"]
        scene_index = int(match.group(1))
        seconds = float(match.group(2))
        scene = scene_by_index[scene_index]
        assert scene["start"] <= seconds < scene["end"]
        assert seconds == pytest.approx(float(plan["time"]), abs=1e-9)
        assert str(plan["filename"]) == (
            f"ep1_s{scene_index}_{frames.format_seconds(plan['time'])}.jpg"
        )


# ---------- B. 覆盖率与降级 ----------


def test_b5_coverage_thresholds_and_union() -> None:
    full = [
        {"start": 0.0, "end": 20.0, "text": "前半"},
        {"start": 20.0, "end": 54.0, "text": "后半"},
    ]
    assert coverage.covered_duration(full, 54.0) == pytest.approx(54.0)
    assert coverage.coverage_ratio(full, 54.0) == pytest.approx(1.0)
    assert coverage.classify_coverage(1.0) == ("high", False)

    # 0.9 / 0.6 / 0.59 三个分档边界，用 100s 避免浮点截断干扰。
    for ratio, end, level in ((0.9, 90.0, "high"), (0.6, 60.0, "mid"), (0.59, 59.0, "low")):
        segments = [{"start": 0.0, "end": end, "text": "x"}]
        actual = coverage.coverage_ratio(segments, 100.0)
        assert actual == pytest.approx(ratio)
        assert coverage.classify_coverage(actual) == (level, level == "low")

    assert coverage.classify_coverage(0.8999) == ("mid", False)
    assert coverage.classify_coverage(0.5999) == ("low", True)

    # 重叠区间不能重复计时。
    overlapping = [
        {"start": 0.0, "end": 10.0, "text": "a"},
        {"start": 5.0, "end": 15.0, "text": "b"},
    ]
    assert coverage.covered_duration(overlapping, 20.0) == pytest.approx(15.0)


def test_b6_no_asr_config_degrades_with_isolated_data_dir(
    monkeypatch, tmp_path: Path, flat_video: Path
) -> None:
    data_dir = _isolate_data_dir(monkeypatch, tmp_path)
    session = _settings_session()  # 无 settings 行 -> 无 ASR Key
    video = FakeVideo(9001, flat_video, duration_s=10.0)

    result = preprocess_mod.preprocess_video(video, force=True, db=session)

    assert preprocess_mod.settings.data_dir == data_dir
    assert result["asr_missing"] is True
    assert result["low_subtitle"] is True
    assert result["coverage_level"] == "low"
    assert result["coverage"] == 0.0
    assert result["subtitle_sources"] == []
    assert result["asr_pending_review"] is False
    assert any("API Key" in warning for warning in result["warnings"])

    episodes_path = data_dir / "work" / "9001" / "episodes.json"
    assert episodes_path.is_file()
    assert json.loads(episodes_path.read_text(encoding="utf-8")) == result
    assert len(result["scenes"]) == 1
    names = result["scenes"][0]["frames"]
    assert len(names) == 6, "低字幕 5 帧 + 开场联系表"
    assert names[-1] == "ep1_hook_sheet.jpg"
    for name in names:
        assert (data_dir / "work" / "9001" / "frames" / name).is_file()


def test_b7_probe_cc_local_returns_none() -> None:
    for source_type in ("local", "file"):
        video = SimpleNamespace(
            source_type=source_type, source_url="https://example.com/video"
        )
        assert cc_probe.probe_cc(video) is None

    no_url = SimpleNamespace(source_type="url", source_url="")
    assert cc_probe.probe_cc(no_url) is None


# ---------- C. ASR 边界 ----------


def test_c8a_fake_server_parses_segments(asr_server, tmp_path: Path) -> None:
    server = asr_server("normal")
    audio = _fake_audio(tmp_path)

    result = asr_mod.transcribe(audio, duration=10.0, config=_asr_config(server))

    assert result == [
        {"start": 0.0, "end": 1.5, "text": "你好", "source": "asr"},
        {"start": 1.5, "end": 3.25, "text": "世界", "source": "asr"},
    ]
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request["path"] == "/v1/audio/transcriptions"
    assert request["auth"] == "Bearer sk-test"
    assert b'name="model"' in request["body"]
    assert b"verbose_json" in request["body"]


def test_c8b_missing_or_empty_segments_degrade_gracefully(asr_server, tmp_path: Path) -> None:
    server = asr_server("empty")
    audio = _fake_audio(tmp_path)

    assert asr_mod.transcribe(audio, duration=10.0, config=_asr_config(server)) == []

    server.mode = "missing_segments"
    assert asr_mod.transcribe(audio, duration=10.0, config=_asr_config(server)) == []

    # 只有整段 text、无时间轴时按整片兜底，仍不崩。
    server.mode = "text_only"
    assert asr_mod.transcribe(audio, duration=10.0, config=_asr_config(server)) == [
        {"start": 0.0, "end": 10.0, "text": "整段台词", "source": "asr"}
    ]

    malformed = {
        "segments": [
            "not-a-dict",
            {"start": "bad", "end": 1.0, "text": "t"},
            {"start": 1.0, "end": 1.0, "text": "零时长"},
        ]
    }
    assert asr_mod.parse_transcription(malformed, 10.0) == []
    assert asr_mod.parse_transcription({}, 10.0) == []


def test_c8c_server_error_retries_then_caller_degrades(
    asr_server, monkeypatch, tmp_path: Path, flat_video: Path
) -> None:
    monkeypatch.setattr(asr_mod.time, "sleep", lambda _seconds: None)
    server = asr_server("error500")
    audio = _fake_audio(tmp_path)

    with pytest.raises(asr_mod.AsrRequestError) as exc_info:
        asr_mod.transcribe(audio, duration=10.0, config=_asr_config(server))
    assert len(server.requests) == 3, "首次 + 2 次重试"
    assert "500" in str(exc_info.value)

    data_dir = _isolate_data_dir(monkeypatch, tmp_path)
    session = _settings_session(
        {
            "asr_base_url": _asr_config(server).base_url,
            "asr_api_key": "sk-test",
            "asr_model_name": "whisper-1",
        }
    )
    video = FakeVideo(9002, flat_video, duration_s=10.0)
    result = preprocess_mod.preprocess_video(video, force=True, db=session)

    assert len(server.requests) == 6, "编排层应走同一套 3 次重试"
    # ASR 调用失败与缺配置同语义：台词通道没产出即标 missing
    assert result["asr_missing"] is True
    assert any("ASR 转写失败" in warning for warning in result["warnings"])
    assert result["subtitle_sources"] == []
    assert result["coverage"] == 0.0
    assert (data_dir / "work" / "9002" / "episodes.json").is_file()


def test_c8d_slow_server_times_out_and_caller_survives(
    asr_server, monkeypatch, tmp_path: Path, flat_video: Path
) -> None:
    server = asr_server("slow")
    audio = _fake_audio(tmp_path)

    started = time.monotonic()
    with pytest.raises(asr_mod.AsrRequestError):
        asr_mod.transcribe(
            audio,
            duration=10.0,
            config=_asr_config(server),
            timeout=1,
            retries=0,
        )
    assert time.monotonic() - started < 4.0, "1s 超时不应被 5s 慢响应拖住"

    data_dir = _isolate_data_dir(monkeypatch, tmp_path)

    def slow_transcribe(path, *, duration=None, db=None):
        return asr_mod.transcribe(
            path,
            duration=duration,
            config=_asr_config(server),
            timeout=1,
            retries=0,
            ffmpeg=str(FFMPEG),
        )

    monkeypatch.setattr(preprocess_mod, "transcribe", slow_transcribe)
    video = FakeVideo(9003, flat_video, duration_s=10.0)

    started = time.monotonic()
    result = preprocess_mod.preprocess_video(video, force=True, db=_settings_session())
    assert time.monotonic() - started < 6.0
    assert result["asr_missing"] is True
    assert any("ASR 转写失败" in warning for warning in result["warnings"])
    assert (data_dir / "work" / "9003" / "episodes.json").is_file()


def test_c9_missing_asr_config_raises_config_error(tmp_path: Path) -> None:
    audio = _fake_audio(tmp_path)

    cases = [
        asr_mod.AsrConfig("http://127.0.0.1:1/v1", "", "whisper-1"),
        asr_mod.AsrConfig("", "sk-test", "whisper-1"),
        asr_mod.AsrConfig("http://127.0.0.1:1/v1", "sk-test", ""),
    ]
    for index, config in enumerate(cases):
        with pytest.raises(asr_mod.AsrConfigError) as exc_info:
            asr_mod.transcribe(audio, config=config)
        if index == 0:
            assert "API Key" in str(exc_info.value)

    assert issubclass(asr_mod.AsrConfigError, asr_mod.AsrError)

    empty_row = _settings_session(
        {
            "default_base_url": "",
            "default_api_key": "",
            "default_model_name": "",
            "asr_base_url": "",
            "asr_api_key": "",
            "asr_model_name": "",
        }
    )
    assert asr_mod.load_asr_config(empty_row) == asr_mod.AsrConfig("", "", "")


# ---------- D. 幂等与产物 ----------


@_skip_no_pil
def test_d10_episodes_schema_integrated(asr_server, monkeypatch, tmp_path: Path, flat_video: Path) -> None:
    server = asr_server("full")
    data_dir = _isolate_data_dir(monkeypatch, tmp_path)
    session = _settings_session(
        {
            "asr_base_url": _asr_config(server).base_url,
            "asr_api_key": "sk-test",
            "asr_model_name": "whisper-1",
        }
    )
    video = FakeVideo(9100, flat_video, duration_s=None)  # 走 probe_duration 兜底

    result = preprocess_mod.preprocess_video(video, force=True, db=session)

    required = {
        "ep",
        "duration",
        "scenes",
        "coverage",
        "coverage_level",
        "subtitle_sources",
        "asr_pending_review",
        "low_subtitle",
        "asr_missing",
    }
    assert required <= set(result)
    assert result["ep"] == 1
    assert result["duration"] == pytest.approx(10.0)
    assert result["coverage"] == pytest.approx(1.0)
    assert result["coverage_level"] == "high"
    assert result["low_subtitle"] is False
    assert result["subtitle_sources"] == ["asr"]
    assert result["asr_pending_review"] is True
    assert result["asr_missing"] is False

    assert len(result["scenes"]) == 1
    scene = result["scenes"][0]
    assert {"id", "start", "end", "subtitle", "asr_text", "frames"} <= set(scene)
    assert scene["id"] == "EP1-S1"
    assert scene["start"] == 0.0
    assert scene["end"] == pytest.approx(10.0)
    assert scene["subtitle"] == ["完整", "结束"]
    assert scene["asr_text"] == "完整 结束"
    assert len(scene["frames"]) == 5, "普通场景 4 帧 + 开场联系表"
    assert scene["frames"][-1] == "ep1_hook_sheet.jpg"

    episodes_path = data_dir / "work" / "9100" / "episodes.json"
    assert json.loads(episodes_path.read_text(encoding="utf-8")) == result
    rows = _pil_jpegs(data_dir / "work" / "9100" / "frames")
    assert len(rows) == 5
    assert all(row["format"] == "JPEG" and row["width"] > 0 for row in rows)


def test_d11_cache_hit_skips_recompute(monkeypatch, tmp_path: Path, flat_video: Path) -> None:
    data_dir = _isolate_data_dir(monkeypatch, tmp_path)
    video = FakeVideo(9200, flat_video, duration_s=10.0)

    first = preprocess_mod.preprocess_video(video, force=True, db=_settings_session())
    episodes_path = data_dir / "work" / "9200" / "episodes.json"
    frames_dir = data_dir / "work" / "9200" / "frames"
    assert episodes_path.is_file()

    episodes_mtime = episodes_path.stat().st_mtime_ns
    frames_mtime = {
        path.name: path.stat().st_mtime_ns for path in frames_dir.glob("*.jpg")
    }
    assert frames_mtime
    time.sleep(1.05)  # 若被重写，mtime 必然变化

    def _boom(*_args, **_kwargs):
        raise AssertionError("force=False 缓存命中时不应重算")

    for name in ("probe_cc", "transcribe", "detect_scenes", "extract_frames"):
        monkeypatch.setattr(preprocess_mod, name, _boom)

    started = time.monotonic()
    second = preprocess_mod.preprocess_video(video, force=False, db=_settings_session())
    elapsed = time.monotonic() - started

    assert second == first
    assert elapsed < 0.5, f"缓存命中耗时 {elapsed:.3f}s，疑似重算"
    assert episodes_path.stat().st_mtime_ns == episodes_mtime
    assert {
        path.name: path.stat().st_mtime_ns for path in frames_dir.glob("*.jpg")
    } == frames_mtime
