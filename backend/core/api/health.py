"""健康检查：供桌面壳判断 sidecar 是否就绪。"""

from fastapi import APIRouter

from core import __version__

router = APIRouter(tags=["health"])


@router.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "name": "dramatools", "version": __version__}


@router.get("/api/ready")
def ready() -> dict[str, str]:
    return {"status": "ready", "name": "dramatools", "version": __version__}
