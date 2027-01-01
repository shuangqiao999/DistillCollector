"""AI 出题生成 API — 题集来源扩展：自然语言 → 教师模型出题 → CSV → 自动入库。

端点：
- POST /api/projects/{id}/qgen/parse          需求解析（同步单次调用，返回可编辑计划）
- POST /api/projects/{id}/qgen                创建出题任务（202，后台执行）
- GET  /api/projects/{id}/qgen                任务列表
- GET  /api/qgen/{job_id}                     任务状态
- POST /api/qgen/{job_id}/cancel              取消（批次边界生效，已完成部分保留）
- GET  /api/qgen/{job_id}/files/questions.csv 下载生成的 CSV
- GET  /api/projects/{id}/qgen/{job_id}/progress  SSE 进度
"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from ..infra.events import bus
from ..services import qgen_service
from ..services.qgen_service import QgenServiceError

router = APIRouter(tags=["qgen"])


class ParseRequest(BaseModel):
    request_text: str = Field(..., min_length=2, max_length=4000)


class TopicInput(BaseModel):
    name: str = Field(..., max_length=100)
    count: int = Field(0, ge=0)


class PlanInput(BaseModel):
    total: int = Field(0, ge=0, description="总题数（0 = 由后端回退默认 50）")
    subject: str = Field("", max_length=100)
    style: str = Field("", max_length=200)
    extra: str = Field("", max_length=1000)
    topics: list[TopicInput] = Field(default_factory=list)
    difficulty: dict[str, int] = Field(
        default_factory=dict, description="难度权重 {易, 中, 难}"
    )


class QgenCreateRequest(BaseModel):
    request_text: str = Field("", max_length=4000, description="原始自然语言需求（留痕）")
    plan: PlanInput
    auto_import: bool = Field(True, description="生成后自动走导入管线入库")
    concurrency: int = Field(2, ge=1, le=4, description="批次并发（1-4）")


def _err(e: QgenServiceError) -> Response:
    return Response(
        content=json.dumps({"detail": e.detail}, ensure_ascii=False).encode("utf-8"),
        status_code=e.status_code,
        media_type="application/json",
    )


def _plan_dict(p: PlanInput) -> dict:
    return {
        "total": p.total,
        "subject": p.subject,
        "style": p.style,
        "extra": p.extra,
        "topics": [{"name": t.name, "count": t.count} for t in p.topics],
        "difficulty": dict(p.difficulty),
    }


@router.post("/api/projects/{project_id}/qgen/parse")
def parse_qgen_request(project_id: int, body: ParseRequest):
    """自然语言 → 出题计划（同步；教师模型单次调用，前端给足超时）。"""
    try:
        return {"plan": qgen_service.parse_request(project_id, body.request_text)}
    except QgenServiceError as e:
        return _err(e)


@router.post("/api/projects/{project_id}/qgen", status_code=202)
def create_qgen(project_id: int, body: QgenCreateRequest):
    try:
        return qgen_service.create_qgen(
            project_id,
            body.request_text,
            _plan_dict(body.plan),
            auto_import=body.auto_import,
            concurrency=body.concurrency,
        )
    except QgenServiceError as e:
        return _err(e)


@router.get("/api/projects/{project_id}/qgen")
def list_qgen(project_id: int):
    try:
        return {"jobs": qgen_service.list_qgen(project_id)}
    except QgenServiceError as e:
        return _err(e)


@router.get("/api/qgen/{job_id}")
def get_qgen(job_id: int):
    try:
        return qgen_service.get_qgen(job_id)
    except QgenServiceError as e:
        return _err(e)


@router.post("/api/qgen/{job_id}/cancel")
def cancel_qgen(job_id: int):
    try:
        return qgen_service.cancel_qgen(job_id)
    except QgenServiceError as e:
        return _err(e)


@router.get("/api/qgen/{job_id}/files/questions.csv")
def download_qgen_csv(job_id: int):
    try:
        path = qgen_service.get_qgen_csv_path(job_id)
    except QgenServiceError as e:
        return _err(e)
    return FileResponse(path, filename="questions.csv")


# ── SSE 进度（快照先行：订阅前已结束的任务不丢结果，对齐导出）──


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.get("/api/projects/{project_id}/qgen/{job_id}/progress")
async def qgen_progress(project_id: int, job_id: int):
    channel = f"qgen:{job_id}"
    q = bus.subscribe(channel)

    async def gen():
        try:
            try:
                snap = qgen_service.get_qgen(job_id)
                yield _sse("snapshot", {"job": snap})
                if snap["status"] != "running":
                    return
            except QgenServiceError:
                yield _sse("failed", {"message": "出题任务不存在"})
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
