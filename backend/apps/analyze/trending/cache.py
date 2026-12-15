"""TikTok 榜单、剧集和封面缓存；超过保留期后定时清理。"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

from core.config import settings

RANKING_CACHE_TTL = 7 * 24 * 60 * 60
_cleaner_stop = threading.Event()
_cleaner: threading.Thread | None = None


def ranking_cache_path() -> Path:
    return settings.data_dir / "trending" / "ranking_us.json"


def episode_cache_path(drama_id: str) -> Path:
    digest = hashlib.sha256(str(drama_id).encode("utf-8")).hexdigest()
    return settings.data_dir / "trending" / "episodes" / f"{digest}.json"


def load_episodes(drama_id: str) -> dict | None:
    cleanup_expired_cache()
    path = episode_cache_path(drama_id)
    try:
        if time.time() - path.stat().st_mtime >= RANKING_CACHE_TTL:
            path.unlink(missing_ok=True)
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("episodes"), list):
        return None
    return payload


def save_episodes(drama_id: str, payload: dict) -> None:
    path = episode_cache_path(drama_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def load_ranking(max_age: int = RANKING_CACHE_TTL) -> dict | None:
    # max_age=0 是封面回源专用的“忽略新鲜度读取”，不能让清理器先删掉 URL 索引。
    if max_age > 0:
        cleanup_expired_cache()
    path = ranking_cache_path()
    try:
        age = time.time() - path.stat().st_mtime
        if max_age > 0 and age >= max_age:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return None
    return payload


def cleanup_expired_cache(now: float | None = None) -> int:
    root = settings.data_dir / "trending"
    cutoff = (time.time() if now is None else now) - RANKING_CACHE_TTL
    removed = 0
    for folder in (root / "covers", root / "covers_full", root / "episodes"):
        if not folder.is_dir():
            continue
        for path in folder.rglob("*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
    ranking = ranking_cache_path()
    try:
        if ranking.is_file() and ranking.stat().st_mtime < cutoff:
            ranking.unlink()
            removed += 1
    except OSError:
        pass
    return removed


def clear_cache() -> int:
    root = settings.data_dir / "trending"
    removed = 0
    ranking = ranking_cache_path()
    paths = [ranking]
    for folder in (root / "covers", root / "covers_full", root / "episodes"):
        if folder.is_dir():
            paths.extend(folder.rglob("*"))
    for path in paths:
        try:
            if path.is_file():
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def start_cache_cleaner() -> None:
    global _cleaner
    cleanup_expired_cache()
    if _cleaner is not None and _cleaner.is_alive():
        return

    def clean_periodically() -> None:
        while not _cleaner_stop.wait(3600):
            cleanup_expired_cache()

    _cleaner_stop.clear()
    _cleaner = threading.Thread(
        target=clean_periodically,
        name="trending-cache-cleaner",
        daemon=True,
    )
    _cleaner.start()


def stop_cache_cleaner() -> None:
    _cleaner_stop.set()


def save_ranking(payload: dict) -> None:
    cleanup_expired_cache()
    path = ranking_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
