"""Token 用量统计 API — GET /api/usage（参照 Memora v0.14.0 用量页）。

聚合视图：总计（全史）+ 按场景 + 按天（近 N 天）+ 最近明细。
纯读接口，无副作用；数据为 append-only 计量行（不含题目内容）。
"""
from __future__ import annotations

from fastapi import APIRouter, Query

from ..services import token_service

router = APIRouter(tags=["usage"])


@router.get("/api/usage")
def get_usage(days: int = Query(30, ge=1, le=365, description="按天趋势窗口")):
    return token_service.summary(days=days)