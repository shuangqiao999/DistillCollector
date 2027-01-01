"""收集 API — 设计书 §6.3（触发收集 / 记录列表 / 单条重试）+ §8 扩展。

补充端点（审查报告 §2 决策）：
- POST /api/projects/{id}/collect/stop          停止收集（剩余记录留 pending）
- POST /api/projects/{id}/collect/retry-failed  批量重试失败记录
- GET  /api/projects/{id}/collect/status        收集是否进行中（轮询兜底）
- GET  /api/records/{id}                        记录详情 + 尝试历史
- POST /api/projects/{id}/records               单条提示录入（§1.2）
- GET  /api/collection/recovery                 重启恢复信息（§8.2）
进度：GET /api/projects/{id}/collect/progress SSE（channel collect:{id}）。
"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from ..infra.events import bus
from ..services import collect_service
from ..services.collect_service import CollectOptions, CollectServiceError

router = APIRouter(tags=["collect"])


# ── 请求模型 ──


class CollectRequest(BaseModel):
    concurrency: int | None = Field(default=None, ge=1, le=64)
    qps: float | None = Field(default=None, ge=0)
    # 审查第 2 轮 M3：0 会让重试循环为空（服务层已兜底至少 1 次，
    # API 层直接拒绝更清晰）
    max_retries: int | None = Field(default=None, ge=1, le=10)
    timeout_s: float | None = Field(default=None, gt=0, le=600)
    only_failed: bool = False  # True = 仅重试 failed 记录（重置 pending 后收集）


class RecordCreate(BaseModel):
    prompt: str = Field(min_length=1)
    system_prompt: str | None = None


# ── 异常 → JSON ──


def _err(e: CollectServiceError) -> Response:
    return Response(
        content=json.dumps({"detail": e.detail}, ensure_ascii=False).encode("utf-8"),
        status_code=e.status_code,
        media_type="application/json",
    )


def _options(body: CollectRequest) -> CollectOptions:
    from ..config import config

    return CollectOptions(
        concurrency=body.concurrency or config.collect_concurrency,
        qps=body.qps if body.qps is not None else config.collect_qps,
        max_retries=(
            body.max_retries
            if body.max_retries is not None
            else config.collect_max_retries
        ),
        timeout_s=body.timeout_s or config.collect_request_timeout_s,
        backoff_base_s=config.collect_backoff_base_s,
    )


# ── 收集触发与控制 ──


@router.post("/api/projects/{project_id}/collect", status_code=202)
def start_collect(project_id: int, body: CollectRequest):
    try:
        return collect_service.start_collection(
            project_id, _options(body), only_failed=body.only_failed
        )
    except CollectServiceError as e:
        return _err(e)


@router.post("/api/projects/{project_id}/collect/stop")
def stop_collect(project_id: int):
    try:
        return collect_service.stop_collection(project_id)
    except CollectServiceError as e:
        return _err(e)


@router.get("/api/projects/{project_id}/collect/status")
def collect_status(project_id: int):
    from sqlmodel import Session, func, select

    from ..infra.db import get_engine
    from ..models.tables import Project, PromptRecord

    # 审查第 2 轮 L6：项目不存在 → 404（与其他收集端点语义一致，
    # 前端可据此区分「项目没了」与「没有记录」）
    try:
        with Session(get_engine()) as s:
            if s.get(Project, project_id) is None:
                raise CollectServiceError(404, "项目不存在")
            by_status = dict(
                s.exec(
                    select(PromptRecord.status, func.count())
                    .where(PromptRecord.project_id == project_id)
                    .group_by(PromptRecord.status)
                ).all()
            )
    except CollectServiceError as e:
        return _err(e)
    return {
        "active": collect_service.is_collection_active(project_id),
        "by_status": by_status,
    }


# ── 记录 ──


@router.get("/api/projects/{project_id}/records")
def list_records(
    project_id: int,
    status: str = Query("", description="按状态筛选（pending/running/completed/failed/skipped）"),
    q: str = Query("", description="prompt 子串搜索"),
    batch_id: int | None = Query(None),
    review: str = Query(
        "", description="按抽检状态筛选（approved/rejected/unreviewed）"
    ),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    try:
        return collect_service.list_records(
            project_id,
            status=status or None,
            q=q or None,
            batch_id=batch_id,
            review=review or None,
            limit=limit,
            offset=offset,
        )
    except CollectServiceError as e:
        return _err(e)


@router.post("/api/projects/{project_id}/records", status_code=201)
def create_record(project_id: int, body: RecordCreate):
    try:
        return {
            "record": collect_service.create_record(
                project_id, body.prompt, body.system_prompt
            )
        }
    except CollectServiceError as e:
        return _err(e)


@router.get("/api/records/{record_id}")
def get_record(record_id: int):
    try:
        return collect_service.get_record(record_id)
    except CollectServiceError as e:
        return _err(e)


@router.post("/api/records/{record_id}/retry", status_code=202)
def retry_record(record_id: int):
    try:
        return collect_service.retry_record(record_id)
    except CollectServiceError as e:
        return _err(e)


@router.post("/api/projects/{project_id}/collect/retry-failed", status_code=202)
def retry_failed(project_id: int):
    try:
        return collect_service.start_collection(
            project_id, only_failed=True
        )
    except CollectServiceError as e:
        return _err(e)


# ── 重启恢复信息（设计书 §8.2）──


@router.get("/api/collection/recovery")
def collection_recovery(request: Request):
    return getattr(request.app.state, "recovery", {"reset": 0, "projects": {}})


# ── SSE 进度 ──


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.get("/api/projects/{project_id}/collect/progress")
async def collect_progress(project_id: int):
    channel = f"collect:{project_id}"
    q = bus.subscribe(channel)

    async def gen():
        try:
            # 快照先行：订阅前的状态不丢失
            try:
                snap = {
                    "project_id": project_id,
                    "active": collect_service.is_collection_active(project_id),
                    **collect_service.list_records(project_id, limit=1),
                }
                snap.pop("records", None)
                yield _sse("snapshot", snap)
            except CollectServiceError:
                yield _sse("snapshot", {"project_id": project_id, "status": "missing"})
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"  # 心跳保活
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