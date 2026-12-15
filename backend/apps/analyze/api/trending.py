"""TikTok 短剧热播榜、浏览器选择及缓存管理接口。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from apps.analyze.models.project import Project
from apps.analyze.trending import cache
from apps.analyze.trending.cookies import (
    TrendingAuthError,
    browser_preference,
    proxy_preference,
    set_browser,
    set_proxy,
)
from apps.analyze.trending.login import login_status, start_import, start_login
from apps.analyze.trending.scraper import TrendingFetchError, fetch_episodes, fetch_ranking
from core.database import SessionLocal, get_db

router = APIRouter(prefix="/api/trending", tags=["trending"])

_TITLE_MAX = 500
_ID_MAX = 100


class DownloadEpisode(BaseModel):
    ep: int = Field(ge=1, le=10)  # 与项目集号 1-10 不变量对齐
    item_id: str = Field(min_length=1, max_length=_ID_MAX)
    author_unique_id: str = Field(min_length=1, max_length=200)


class BrowserChoice(BaseModel):
    browser: str


class ProxyChoice(BaseModel):
    proxy: str = Field(max_length=500)


class DownloadRequest(BaseModel):
    drama_id: str = Field(min_length=1, max_length=_ID_MAX)
    title: str = Field(min_length=1, max_length=_TITLE_MAX)
    episodes: list[DownloadEpisode] = Field(min_length=1, max_length=10)
    # 前端先建空项目再带过来；为空时保持旧的未归属下载行为
    project_id: int | None = None

    @field_validator("episodes")
    @classmethod
    def unique_episode_numbers(cls, episodes: list[DownloadEpisode]) -> list[DownloadEpisode]:
        if len({episode.ep for episode in episodes}) != len(episodes):
            raise ValueError("下载集号不能重复")
        return episodes


def _call_upstream(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return func(*args, **kwargs)
    except TrendingAuthError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except TrendingFetchError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/browser")
def get_browser_preference() -> dict[str, str]:
    try:
        return {"browser": browser_preference()}
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put("/browser")
def put_browser_preference(payload: BrowserChoice) -> dict[str, str]:
    try:
        return set_browser(payload.browser)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/login")
def get_login_status() -> dict[str, Any]:
    return login_status()


@router.post("/login")
def post_login() -> dict[str, Any]:
    start_login()
    return login_status()


@router.post("/login/import")
def post_login_import() -> dict[str, Any]:
    start_import()
    return login_status()


class ManualLoginBody(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)


@router.post("/login/manual")
def post_login_manual(payload: ManualLoginBody) -> dict[str, Any]:
    from apps.analyze.trending.manual_import import run_manual_import

    error = run_manual_import(payload.text)
    if error:
        return {**login_status(), "status": "error", "message": error, "mode": "manual"}
    return login_status()


@router.post("/login/clipboard")
def post_login_clipboard() -> dict[str, Any]:
    from apps.analyze.trending.manual_import import (
        read_clipboard_text,
        run_manual_import,
    )

    text = read_clipboard_text()
    if not text.strip():
        return {
            **login_status(),
            "status": "error",
            "message": "剪贴板为空，请先在 Chrome 扩展中点「复制 TikTok 登录态」",
            "mode": "manual",
        }
    error = run_manual_import(text)
    if error:
        return {**login_status(), "status": "error", "message": error, "mode": "manual"}
    return login_status()


@router.get("/proxy")
def get_proxy_preference() -> dict[str, str]:
    return {"proxy": proxy_preference()}


@router.put("/proxy")
def put_proxy_preference(payload: ProxyChoice) -> dict[str, str]:
    try:
        return set_proxy(payload.proxy)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/cache")
def delete_trending_cache() -> dict[str, int]:
    return {"removed": cache.clear_cache()}


@router.get("/shortdrama")
def get_shortdrama(refresh: bool = False, cache_only: bool = False) -> dict[str, Any]:
    if cache_only:
        return _call_upstream(fetch_ranking, refresh=False, cache_only=True)
    return _call_upstream(fetch_ranking, refresh=refresh)


def _ranking_cover_url(drama_id: str) -> str | None:
    # 签名地址可能已过期，但仍用于触发一次重下；这里忽略缓存 TTL 只为找到 URL
    ranking = cache.load_ranking(max_age=0)
    if not ranking:
        return None
    for item in ranking.get("items") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("drama_id") or "") == drama_id:
            cover = item.get("cover")
            return str(cover) if cover else None
    return None


def _cover_response(path: Path) -> FileResponse:
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/cover/{drama_id}")
def get_cover(drama_id: str) -> FileResponse:
    # 只接受纯数字 ID；int 归一化同时阻断 ../ 一类路径穿越写法
    try:
        normalized = str(int(drama_id))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="封面不可用") from exc

    # covers 链含 httpx/PIL，冷启动约 180ms，只在封面请求路径导入
    from apps.analyze.trending.covers import cover_path, ensure_cover

    path = cover_path(normalized)
    if path.is_file():
        return _cover_response(path)

    url = _ranking_cover_url(normalized)
    if url:
        generated = ensure_cover(normalized, url)
        if generated is not None and generated.is_file():
            return _cover_response(generated)

    # 预取线程可能在前面检查之后刚写完文件
    if path.is_file():
        return _cover_response(path)
    raise HTTPException(status_code=404, detail="封面不可用")


@router.get("/cover/{drama_id}/full")
def get_full_cover(drama_id: str) -> FileResponse:
    # 与缩略图一致：int 归一化同时阻断 ../ 一类路径穿越写法
    try:
        normalized = str(int(drama_id))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="原图不可用") from exc

    from apps.analyze.trending.covers import ensure_full_cover, full_cover_path

    path = full_cover_path(normalized)
    if path.is_file():
        return _cover_response(path)

    url = _ranking_cover_url(normalized)
    if url:
        generated = ensure_full_cover(normalized, url)
        if generated is not None and generated.is_file():
            return _cover_response(generated)

    # 预取线程可能在前面检查之后刚写完文件
    if path.is_file():
        return _cover_response(path)
    raise HTTPException(status_code=404, detail="原图不可用")


@router.get("/shortdrama/{drama_id}/episodes")
def get_shortdrama_episodes(
    drama_id: str,
    first_item_id: str | None = None,
    author_unique_id: str | None = None,
) -> dict[str, Any]:
    # drama_id 会拼进浏览器访问的 URL，收窄为纯数字并限长
    if not drama_id.isdigit() or len(drama_id) > 30:
        raise HTTPException(status_code=400, detail="drama_id 不合法")
    return _call_upstream(
        fetch_episodes,
        drama_id,
        first_item_id=first_item_id,
        author_unique_id=author_unique_id,
    )


@router.post("/download", status_code=201)
def post_download(
    payload: DownloadRequest, db: Session = Depends(get_db)
) -> dict[str, str]:
    if payload.project_id is not None and db.get(Project, payload.project_id) is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    # download 链含 yt_dlp，冷启动约 70ms，只在下载请求路径导入
    from apps.analyze.trending.download import create_download_job

    job_id = create_download_job(
        SessionLocal,
        payload.title,
        [episode.model_dump() for episode in payload.episodes],
        project_id=payload.project_id,
    )
    return {"job_id": job_id}


@router.get("/download/{job_id}")
def get_download(job_id: str) -> dict[str, Any]:
    from apps.analyze.trending.download import get_download_job

    job = get_download_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="下载任务不存在")
    return job
