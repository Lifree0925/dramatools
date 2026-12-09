"""AI 分层拆解端点：触发 P2 并返回落盘汇总。

卡片本体落盘到 work/{video_id}/cards/，S5 渲染入库阶段再消费；
本接口只返回各层数量、降级标记与错误摘要。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.video import Video

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/videos", tags=["analyze"])


@router.post("/{video_id}/analyze")
def run_analyze(video_id: int, db: Session = Depends(get_db)) -> JSONResponse:
    # 拆解管线链冷启动约 220ms，延迟到真正拆解时再导入
    from app.pipeline.p2_analyze.analyze import (
        AnalyzeInputError,
        ConfigurationError,
        ProviderError,
        analyze_video,
    )

    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail="视频不存在")

    try:
        summary = analyze_video(video, db)
    except ConfigurationError as exc:
        # 前端据此跳转设置页；不把底层 Key/配置细节暴露到用户提示里。
        logger.warning("分析被拒绝：模型配置不可用（%s）", exc)
        raise HTTPException(status_code=409, detail="请先在设置页配置模型服务") from exc
    except AnalyzeInputError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=f"模型服务调用失败：{exc}") from exc

    return JSONResponse(content=summary)
