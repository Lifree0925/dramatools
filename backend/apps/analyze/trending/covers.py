"""热播榜封面本地缓存与缩略图。

TikTok 封面图体积大且地址带过期签名，前端直接加载又慢又会 403；榜单抓取后
后台预下载并生成 320x180 缩略图，前端改读本地接口。
"""

from __future__ import annotations

import io
import logging
import os
import random
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from apps.analyze.trending.cookies import collection_proxy
from core.config import settings

logger = logging.getLogger(__name__)

THUMBNAIL_WIDTH = 320
THUMBNAIL_HEIGHT = 180
THUMBNAIL_QUALITY = 82
FULL_COVER_QUALITY = 92
DOWNLOAD_TIMEOUT_SECONDS = 15
FULL_DOWNLOAD_TIMEOUT_SECONDS = 20
DEFAULT_MAX_AGE_DAYS = 7
TIKTOK_REFERER = "https://www.tiktok.com/"

# 缩略图与原图各自维护在途集合：两类预取并发互不影响，也避免同一任务重复下载
_inflight: set[str] = set()
_inflight_lock = threading.Lock()
_full_inflight: set[str] = set()
_full_inflight_lock = threading.Lock()


def cover_dir() -> Path:
    # 每次按当前 data_dir 解析：测试替换数据目录后无需重载模块
    path = settings.data_dir / "trending" / "covers"
    path.mkdir(parents=True, exist_ok=True)
    return path


def cover_path(drama_id: str) -> Path:
    return cover_dir() / f"{drama_id}.jpg"


def full_cover_dir() -> Path:
    # 与缩略图目录同理按当前 data_dir 解析；原图单独存，放大查看直接读本地
    path = settings.data_dir / "trending" / "covers_full"
    path.mkdir(parents=True, exist_ok=True)
    return path


def full_cover_path(drama_id: str) -> Path:
    return full_cover_dir() / f"{drama_id}.jpg"


def _make_thumbnail(raw: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(raw)).convert("RGB")
    width, height = image.size
    if width <= 0 or height <= 0:
        raise ValueError("封面尺寸无效")
    # 等比放大到刚好覆盖 320x180 再居中裁剪，竖版封面裁上下、横版裁左右，不留黑边
    scale = max(THUMBNAIL_WIDTH / width, THUMBNAIL_HEIGHT / height)
    resized_width = max(THUMBNAIL_WIDTH, round(width * scale))
    resized_height = max(THUMBNAIL_HEIGHT, round(height * scale))
    resized = image.resize((resized_width, resized_height), Image.Resampling.LANCZOS)
    left = (resized_width - THUMBNAIL_WIDTH) // 2
    top = (resized_height - THUMBNAIL_HEIGHT) // 2
    return resized.crop(
        (left, top, left + THUMBNAIL_WIDTH, top + THUMBNAIL_HEIGHT)
    )


_MAX_COVER_BYTES = 10 * 1024 * 1024


def _read_limited(response, limit: int = _MAX_COVER_BYTES) -> bytes:
    """流式读响应体并限总量，防恶意/异常图片把内存打爆。"""
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes(64 * 1024):
        total += len(chunk)
        if total > limit:
            raise RuntimeError("封面图片过大")
        chunks.append(chunk)
    return b"".join(chunks)


def ensure_cover(
    drama_id: str,
    url: str | None,
    *,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
) -> Path | None:
    """返回本地缩略图路径；无法获得时返回 None，绝不抛异常。"""
    path = cover_path(drama_id)
    if path.is_file():
        try:
            if time.time() - path.stat().st_mtime < max_age_days * 86_400:
                return path
        except OSError:
            pass
    if not url:
        return path if path.is_file() else None

    # 临时文件名带线程标识，避免预取线程与接口同步生成互相覆盖
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        request_options: dict[str, Any] = {
            "headers": {"Referer": TIKTOK_REFERER},
            "timeout": DOWNLOAD_TIMEOUT_SECONDS,
            "follow_redirects": True,
            "trust_env": False,
        }
        proxy = collection_proxy()
        if proxy:
            request_options["proxy"] = proxy
        with httpx.stream("GET", url, **request_options) as response:
            if response.status_code != 200:
                raise RuntimeError(f"封面下载返回 {response.status_code}")
            raw = _read_limited(response)
        thumbnail = _make_thumbnail(raw)
        thumbnail.save(tmp, format="JPEG", quality=THUMBNAIL_QUALITY)
        os.replace(tmp, path)
        return path
    except Exception as exc:  # noqa: BLE001 封面失败不应影响榜单本身
        logger.debug("下载封面失败 drama=%s：%s", drama_id, exc)
        tmp.unlink(missing_ok=True)
        return path if path.is_file() else None


def ensure_full_cover(
    drama_id: str,
    url: str | None,
    *,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
) -> Path | None:
    """返回本地原图路径；无法获得时返回 None，绝不抛异常。"""
    path = full_cover_path(drama_id)
    if path.is_file():
        try:
            if time.time() - path.stat().st_mtime < max_age_days * 86_400:
                return path
        except OSError:
            pass
    if not url:
        return path if path.is_file() else None

    # 临时文件名带线程标识，预取线程与接口同步下载不会互相覆盖
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        request_options: dict[str, Any] = {
            "headers": {"Referer": TIKTOK_REFERER},
            "timeout": FULL_DOWNLOAD_TIMEOUT_SECONDS,
            "follow_redirects": True,
            "trust_env": False,
        }
        proxy = collection_proxy()
        if proxy:
            request_options["proxy"] = proxy
        with httpx.stream("GET", url, **request_options) as response:
            if response.status_code != 200:
                raise RuntimeError(f"原图下载返回 {response.status_code}")
            content_type = str(response.headers.get("content-type") or "").lower()
            raw = _read_limited(response)
        if content_type.startswith("image/jpeg"):
            # 已是浏览器兼容的 JPEG，原样落盘，省去一次解码重编码
            tmp.write_bytes(raw)
        else:
            image = Image.open(io.BytesIO(raw)).convert("RGB")
            image.save(tmp, format="JPEG", quality=FULL_COVER_QUALITY)
        os.replace(tmp, path)
        return path
    except Exception as exc:  # noqa: BLE001 原图失败不应影响榜单本身
        logger.debug("下载原图失败 drama=%s：%s", drama_id, exc)
        tmp.unlink(missing_ok=True)
        return path if path.is_file() else None


def prefetch_covers(
    items: Iterable[dict[str, Any]], *, max_workers: int = 2
) -> None:
    """后台预取封面；立即返回，失败全部吞掉。"""
    jobs: list[tuple[str, str]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        drama_id = str(item.get("drama_id") or "").strip()
        cover = item.get("cover")
        if drama_id and cover:
            jobs.append((drama_id, str(cover)))
    if not jobs:
        return
    threading.Thread(
        target=_run_prefetch,
        args=(jobs, max_workers),
        name="trending-cover-prefetch",
        daemon=True,
    ).start()


def _run_prefetch(jobs: list[tuple[str, str]], max_workers: int) -> None:
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futures = [
            pool.submit(_prefetch_one, drama_id, url) for drama_id, url in jobs
        ]
        for future in futures:
            try:
                future.result()
            except Exception:
                logger.debug("预取封面任务异常", exc_info=True)


def _prefetch_one(drama_id: str, url: str) -> None:
    with _inflight_lock:
        if drama_id in _inflight:
            return
        _inflight.add(drama_id)
    try:
        ensure_cover(drama_id, url)
    except Exception:
        logger.debug("预取封面失败 drama=%s", drama_id, exc_info=True)
    finally:
        with _inflight_lock:
            _inflight.discard(drama_id)
        # 连续请求间随机停顿，避免短时间密集访问触发风控
        time.sleep(random.uniform(0.4, 1.2))


def prefetch_full_covers(
    items: Iterable[dict[str, Any]], *, max_workers: int = 2
) -> None:
    """后台预取原图；立即返回，失败全部吞掉。"""
    jobs: list[tuple[str, str]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        drama_id = str(item.get("drama_id") or "").strip()
        cover = item.get("cover")
        if drama_id and cover:
            jobs.append((drama_id, str(cover)))
    if not jobs:
        return
    threading.Thread(
        target=_run_full_prefetch,
        args=(jobs, max_workers),
        name="trending-cover-full-prefetch",
        daemon=True,
    ).start()


def _run_full_prefetch(jobs: list[tuple[str, str]], max_workers: int) -> None:
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futures = [
            pool.submit(_prefetch_full_one, drama_id, url)
            for drama_id, url in jobs
        ]
        for future in futures:
            try:
                future.result()
            except Exception:
                logger.debug("预取原图任务异常", exc_info=True)


def _prefetch_full_one(drama_id: str, url: str) -> None:
    with _full_inflight_lock:
        if drama_id in _full_inflight:
            return
        _full_inflight.add(drama_id)
    try:
        ensure_full_cover(drama_id, url)
    except Exception:
        logger.debug("预取原图失败 drama=%s", drama_id, exc_info=True)
    finally:
        with _full_inflight_lock:
            _full_inflight.discard(drama_id)
        # 连续请求间随机停顿，避免短时间密集访问触发风控
        time.sleep(random.uniform(0.4, 1.2))
