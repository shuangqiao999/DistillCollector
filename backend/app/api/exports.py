"""导出 API — 设计书 §6.3/§9 + 人工抽检标记。

端点：
- POST /api/projects/{id}/exports            创建导出（202，后台执行）
- GET  /api/projects/{id}/exports            导出任务列表
- GET  /api/exports/{job_id}                 导出状态
- GET  /api/exports/{job_id}/files/{name}    下载产物（文件名白名单，§10 路径穿越防护）
- POST /api/projects/{id}/exports/preview    门禁 dry-run（不建任务）
- GET  /api/projects/{id}/exports/{job_id}/progress  SSE 进度（§11 export.progress）
- PATCH /api/records/{id}/review             抽检标记（approved true/false/null）
- GET  /api/projects/{id}/review-stats       抽检分布概览
"""
from __future__ import annotations

import asyncio
import json
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from ..infra.events import bus
from ..services import export_service
from ..services.export_service import ExportFilters, ExportServiceError

router = APIRouter(tags=["export"])


# ── 请求模型 ──


class ExportRequest(BaseModel):
    min_response_chars: int = Field(0, ge=0, le=100_000)
    tag: str = Field("", max_length=200, description="metadata 标签筛选 key=value")
    include_unreviewed: bool = True
    exclude_rejected: bool = True
    dedup_responses: bool = True
    pii_policy: str = Field("mask", description="off / mask / drop")
    val_ratio: float = Field(0.0, ge=0, lt=1)
    test_ratio: float = Field(0.0, ge=0, lt=1)
    seed: int = Field(42, ge=0)
    # ── LLM 裁判评分门禁（score_min 非空启用）──
    score_min: float | None = Field(
        None, ge=0, le=10, description="质量评分阈值（0-10），低于则剔除；null=关闭"
    )
    judge_source: Literal["auto", "teacher", "custom"] = Field(
        "auto",
        description="裁判来源：auto=已配置全局裁判则用之，否则项目教师 / teacher=强制教师自评 / custom=自定义端点",
    )
    judge_endpoint: str = Field("", max_length=500, description="custom 必填；teacher 源可显式覆盖")
    judge_model: str = Field("", max_length=200, description="同上")
    judge_api_key: str = Field(
        "", max_length=500, description="只写：不落盘不回传；空=项目/全局 Key"
    )
    judge_concurrency: int = Field(3, ge=1, le=10)


class ReviewRequest(BaseModel):
    approved: bool | None = Field(description="true=通过 false=驳回 null=清除标记")


def _err(e: ExportServiceError) -> Response:
    return Response(
        content=json.dumps({"detail": e.detail}, ensure_ascii=False).encode("utf-8"),
        status_code=e.status_code,
        media_type="application/json",
    )


def _filters(body: ExportRequest) -> ExportFilters:
    return ExportFilters(
        min_response_chars=body.min_response_chars,
        tag=body.tag,
        include_unreviewed=body.include_unreviewed,
        exclude_rejected=body.exclude_rejected,
        dedup_responses=body.dedup_responses,
        pii_policy=body.pii_policy,
        val_ratio=body.val_ratio,
        test_ratio=body.test_ratio,
        seed=body.seed,
        score_min=body.score_min,
        judge_source=body.judge_source,
        judge_endpoint=body.judge_endpoint,
        judge_model=body.judge_model,
        judge_api_key=body.judge_api_key,
        judge_concurrency=body.judge_concurrency,
    )


# ── 导出 ──


@router.post("/api/projects/{project_id}/exports", status_code=202)
def create_export(project_id: int, body: ExportRequest):
    try:
        return export_service.create_export(project_id, _filters(body))
    except ExportServiceError as e:
        return _err(e)


@router.get("/api/projects/{project_id}/exports")
def list_exports(project_id: int):
    try:
        return {"exports": export_service.list_exports(project_id)}
    except ExportServiceError as e:
        return _err(e)


@router.get("/api/exports/{job_id}")
def get_export(job_id: int):
    try:
        return export_service.get_export(job_id)
    except ExportServiceError as e:
        return _err(e)


@router.get("/api/exports/{job_id}/files/{name}")
def download_export_file(job_id: int, name: str):
    try:
        path = export_service.get_export_file(job_id, name)
    except ExportServiceError as e:
        return _err(e)
    return FileResponse(path, filename=name)


@router.post("/api/projects/{project_id}/exports/preview")
def preview_export(project_id: int, body: ExportRequest):
    try:
        return export_service.preview_export(project_id, _filters(body))
    except ExportServiceError as e:
        return _err(e)


# ── 抽检标记 ──


@router.patch("/api/records/{record_id}/review")
def set_review(record_id: int, body: ReviewRequest):
    try:
        return export_service.set_review(record_id, body.approved)
    except ExportServiceError as e:
        return _err(e)


@router.get("/api/projects/{project_id}/review-stats")
def review_stats(project_id: int):
    try:
        return export_service.review_stats(project_id)
    except ExportServiceError as e:
        return _err(e)


# ── SSE 进度（§11：export.progress）──


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.get("/api/projects/{project_id}/exports/{job_id}/progress")
async def export_progress(project_id: int, job_id: int):
    channel = f"export:{job_id}"
    q = bus.subscribe(channel)

    async def gen():
        try:
            # 快照先行：订阅前已结束的任务不丢结果
            try:
                snap = export_service.get_export(job_id)
                yield _sse("snapshot", {"job": snap})
                if snap["status"] != "running":
                    return
            except ExportServiceError:
                yield _sse("failed", {"message": "导出任务不存在"})
                return
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield _sse(str(ev.get("type", "message")), ev)
                if ev.get("type") in ("done", "failed"):
                    break
        finally:
            bus.unsubscribe(channel, q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )