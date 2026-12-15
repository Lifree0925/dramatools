"""云端 ASR：OpenAI 兼容 /audio/transcriptions，输出毫秒级台词时间轴。

ASR 槽位未配置时回落到 default_* 配置；API Key 仍为空必须抛配置缺失异常，
由编排层明确标记「ASR 缺失」，不能静默当作无台词处理。
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx

from apps.analyze.pipeline.p1_preprocess.scenes import (
    FfmpegError,
    FfmpegUnavailable,
    find_ffmpeg,
    run_ffmpeg,
)

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 120
AUDIO_EXTRACT_TIMEOUT = 300
MAX_ATTEMPTS = 3  # 首次 + 2 次退避重试
RETRY_BACKOFF = 1.0
_AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"}
_MIME_BY_SUFFIX = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
}


class AsrError(RuntimeError):
    """ASR 调用失败的基类。"""


class AsrConfigError(AsrError):
    """ASR 必需配置缺失；调用方应提示用户去设置页补全。"""


class AsrRequestError(AsrError):
    """网络、服务端或响应格式错误。"""


@dataclass(frozen=True)
class AsrConfig:
    base_url: str
    api_key: str
    model_name: str

    @property
    def endpoint(self) -> str:
        return self.base_url.rstrip("/") + "/audio/transcriptions"


def load_asr_config(db=None) -> AsrConfig:
    """读取 asr 槽位；槽位字段为空时逐项回落 default_*。"""
    from core.database import SessionLocal
    from core.models.settings import ModelSettings
    from core.services import secret_store

    own_session = db is None
    session = SessionLocal() if own_session else db
    try:
        row = session.get(ModelSettings, 1)
        if row is None:
            return AsrConfig("", "", "")
        return AsrConfig(
            base_url=str(row.asr_base_url or row.default_base_url or "").strip(),
            api_key=(
                secret_store.get_secret("settings/asr")
                or secret_store.get_secret("settings/default")
                or ""
            ).strip(),
            model_name=str(row.asr_model_name or row.default_model_name or "").strip(),
        )
    finally:
        if own_session:
            session.close()


def _validate_config(config: AsrConfig) -> None:
    if not config.api_key:
        raise AsrConfigError("ASR 服务未配置 API Key，请先在设置页配置 ASR 服务")
    if not config.base_url:
        raise AsrConfigError("ASR 服务未配置 Base URL，请先在设置页配置 ASR 服务")
    if not config.model_name:
        raise AsrConfigError("ASR 服务未配置模型名称，请先在设置页配置 ASR 服务")


def _extract_audio(video_path: Path, ffmpeg: str | None) -> tuple[Path, bool]:
    """非音频容器先用 ffmpeg 压成 16k 单声道 mp3，显著减小上传体积。"""
    if video_path.suffix.lower() in _AUDIO_SUFFIXES:
        return video_path, False

    fd, temp_name = tempfile.mkstemp(prefix="dramatools_asr_", suffix=".mp3")
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        binary = ffmpeg or find_ffmpeg()
        proc = run_ffmpeg(
            [
                binary,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(video_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-b:a",
                "32k",
                str(temp_path),
            ],
            timeout=AUDIO_EXTRACT_TIMEOUT,
            action="提取 ASR 音频",
        )
        if proc.returncode != 0 or not temp_path.is_file() or temp_path.stat().st_size == 0:
            raise FfmpegError("音频提取失败")
        return temp_path, True
    except (FfmpegError, FfmpegUnavailable):
        # 提取失败时退回上传原文件：OpenAI 兼容服务通常也接受 mp4/aac。
        temp_path.unlink(missing_ok=True)
        return video_path, False


def _group_words(words: list[dict], duration: float | None) -> list[dict[str, object]]:
    """部分服务只给 words；按停顿和时长切句，保住毫秒时间轴。"""
    groups: list[dict[str, object]] = []
    current: list[dict] = []
    for word in words:
        try:
            # ASR 返回的数值字段类型不保证；非法值走 except 丢弃该词
            start = float(cast(Any, word.get("start")))
            end = float(cast(Any, word.get("end")))
        except (TypeError, ValueError):
            continue
        if current:
            previous_end = float(current[-1].get("end", start))
            span = end - float(current[0].get("start", start))
            if start - previous_end > 0.8 or span > 12.0 or len(current) >= 20:
                groups.append({"words": current})
                current = []
        current.append({**word, "start": start, "end": end})
    if current:
        groups.append({"words": current})

    segments: list[dict[str, object]] = []
    for group in groups:
        items = cast(list[dict], group["words"])
        text = "".join(str(item.get("word") or item.get("text") or "") for item in items).strip()
        start = float(cast(Any, items[0]["start"]))
        end = float(cast(Any, items[-1]["end"]))
        if not text or end <= start:
            continue
        if duration and end > duration:
            end = duration
        segments.append(
            {"start": round(start, 3), "end": round(end, 3), "text": text, "source": "asr"}
        )
    return segments


def parse_transcription(payload: dict, duration: float | None = None) -> list[dict[str, object]]:
    """把 verbose_json 的 segments/words 统一成台词时间轴。"""
    segments: list[dict[str, object]] = []
    raw_segments = payload.get("segments")
    if isinstance(raw_segments, list):
        for item in raw_segments:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            try:
                start = float(item.get("start", 0.0))
                end = float(item.get("end", start))
            except (TypeError, ValueError):
                continue
            if duration:
                start = max(0.0, min(start, duration))
                end = max(0.0, min(end, duration))
            if not text or end <= start:
                continue
            segments.append(
                {"start": round(start, 3), "end": round(end, 3), "text": text, "source": "asr"}
            )
    if segments:
        return segments

    raw_words = payload.get("words")
    if isinstance(raw_words, list):
        words = [item for item in raw_words if isinstance(item, dict)]
        word_segments = _group_words(words, duration)
        if word_segments:
            return word_segments

    text = str(payload.get("text") or "").strip()
    if text and duration and duration > 0:
        # 最后兜底：整段无时间轴时只能覆盖整片，覆盖率会因此虚高，需人工留意。
        return [{"start": 0.0, "end": round(float(duration), 3), "text": text, "source": "asr"}]
    return []


def _request_once(
    client: httpx.Client,
    config: AsrConfig,
    audio_path: Path,
    *,
    duration: float | None,
    timeout: int,
) -> list[dict[str, object]]:
    payload = audio_path.read_bytes()
    mime = _MIME_BY_SUFFIX.get(audio_path.suffix.lower(), "application/octet-stream")
    response = client.post(
        config.endpoint,
        headers={"Authorization": f"Bearer {config.api_key}"},
        data={"model": config.model_name, "response_format": "verbose_json"},
        files={"file": (audio_path.name, payload, mime)},
        timeout=httpx.Timeout(timeout, connect=10.0),
    )
    if response.status_code == 429 or response.status_code >= 500:
        raise AsrRequestError(f"ASR 服务暂时不可用（HTTP {response.status_code}）")
    if response.status_code >= 400:
        raise AsrRequestError(f"ASR 请求被拒绝（HTTP {response.status_code}）")
    try:
        data = response.json()
    except ValueError as exc:
        raise AsrRequestError("ASR 返回的不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise AsrRequestError("ASR 返回结构异常")
    return parse_transcription(data, duration)


def transcribe(
    video_path: str | Path,
    *,
    duration: float | None = None,
    config: AsrConfig | None = None,
    db=None,
    client: httpx.Client | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = MAX_ATTEMPTS - 1,
    ffmpeg: str | None = None,
) -> list[dict[str, object]]:
    """转写视频音频；网络/5xx/429 错误按指数退避重试。"""
    path = Path(video_path)
    if not path.is_file():
        raise AsrRequestError(f"ASR 输入文件不存在：{path}")
    config = config or load_asr_config(db)
    _validate_config(config)

    audio_path, is_temp = _extract_audio(path, ffmpeg)
    own_client = client is None
    http_client = client or httpx.Client()
    try:
        last_error: Exception | None = None
        attempts = max(1, retries + 1)
        for attempt in range(attempts):
            try:
                return _request_once(
                    http_client, config, audio_path, duration=duration, timeout=timeout
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
            except AsrRequestError as exc:
                # 4xx（除 429）重试无意义，直接暴露给编排层降级。
                if "HTTP 429" not in str(exc) and "暂时不可用" not in str(exc):
                    raise
                last_error = exc
            if attempt + 1 < attempts:
                delay = RETRY_BACKOFF * (2**attempt)
                logger.warning("ASR 第 %s 次请求失败，%.1fs 后重试。", attempt + 1, delay)
                time.sleep(delay)
        detail = (
            str(last_error)
            if isinstance(last_error, AsrRequestError)
            else type(last_error).__name__
        )
        raise AsrRequestError(
            f"ASR 请求失败（已重试 {attempts - 1} 次）：{detail}"
        ) from last_error
    finally:
        if own_client:
            http_client.close()
        if is_temp:
            audio_path.unlink(missing_ok=True)
