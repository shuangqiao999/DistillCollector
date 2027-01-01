"""题集导入 API — 设计书 §6.2。

上传方式（审查报告 §2.4 决策）：
- web/开发：原始二进制 body + ?filename=（避免 multipart 大文件缓冲）。
- Tauri 桌面：?path= 引用本地文件（dialog 选择后由后端直接读盘，免跨进程传字节）。
进度：GET /api/imports/{id}/progress SSE（fetch reader 消费，带 Bearer 头）。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlmodel import Session

from ..config import config
from ..domain.dedup import DEDUP_POLICIES
from ..infra.db import get_engine
from ..infra.events import bus
from ..infra.tasks import runner
from ..models.tables import ImportBatch
from ..services import import_service
from ..services.import_service import (
    ERROR_POLICIES,
    ImportServiceError,
    prepare_commit_check,
)

router = APIRouter(tags=["imports"])


# ── 请求模型 ──


class CommitRequest(BaseModel):
    mapping: dict = Field(default_factory=dict)
    dedup_policy: str = "skip"  # skip / overwrite / mark（设计书 §4.3）
    error_policy: str = "record_and_continue"  # record_and_continue / fail_fast
    max_prompt_chars: int | None = None  # 缺省用全局配置（设计书 §5.4：32k）


class RollbackRequest(BaseModel):
    force: bool = False  # True = 连同已完成/失败记录一并删除（设计书 §5.6）


# ── 异常 → JSON ──


def _err(e: ImportServiceError) -> Response:
    return Response(
        content=json.dumps({"detail": e.detail}, ensure_ascii=False).encode("utf-8"),
        status_code=e.status_code,
        media_type="application/json",
    )


# ── 导入创建与批次 ──


@router.post("/api/projects/{project_id}/imports", status_code=201)
async def create_import(
    project_id: int,
    request: Request,
    filename: str = Query("", description="文件名（含扩展名，用于格式判定）"),
    path: str = Query("", description="Tauri 本地文件路径（与 body 二选一）"),
):
    try:
        if path:
            result = import_service.create_import(
                project_id, filename=Path(path).name, source_path=path
            )
            return result
        # 流式接收 body（带大小上限，设计书 §5.5/§10 DoS 防护）
        limit = config.max_file_mb * 1024 * 1024
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise ImportServiceError(
                    413, f"文件超过上限 {config.max_file_mb}MB（设计书 §1.3）"
                )
            chunks.append(chunk)
        if size == 0:
            raise ImportServiceError(422, "空文件")
        if not filename:
            raise ImportServiceError(422, "缺少 filename 参数")
        result = import_service.create_import(
            project_id, filename=filename, content=b"".join(chunks)
        )
        return result
    except ImportServiceError as e:
        return _err(e)


@router.get("/api/projects/{project_id}/imports")
def list_project_imports(project_id: int):
    try:
        return {"batches": import_service.list_imports(project_id)}
    except ImportServiceError as e:
        return _err(e)


@router.get("/api/imports/{batch_id}")
def get_import(batch_id: int):
    try:
        return {"batch": import_service.get_batch(batch_id)}
    except ImportServiceError as e:
        return _err(e)


@router.get("/api/imports/{batch_id}/preview")
def get_import_preview(batch_id: int):
    try:
        return import_service.get_preview(batch_id)
    except ImportServiceError as e:
        return _err(e)


# ── 确认导入 ──


@router.post("/api/imports/{batch_id}/commit", status_code=202)
def commit_import(batch_id: int, body: CommitRequest):
    """映射同步预检（缺列整批拒绝，设计书 §5.4）→ 后台流式入库。"""
    try:
        with Session(get_engine()) as session:
            batch = session.get(ImportBatch, batch_id)
            if batch is None:
                raise ImportServiceError(404, "批次不存在")
            # 审查第 2 轮 M1：submit 前原子占位（消除检查→任务启动的 TOCTOU；
            # 占位失败即 409，任务结束时由 run_commit 释放）
            if not import_service.try_begin_commit(batch_id):
                raise ImportServiceError(409, "批次正在入库中，请勿重复提交")
            try:
                prepare_commit_check(
                    batch, body.mapping, body.dedup_policy, body.error_policy
                )
                runner.submit(
                    import_service.run_commit,
                    batch_id,
                    body.mapping,
                    body.dedup_policy,
                    body.error_policy,
                    body.max_prompt_chars or config.max_prompt_chars,
                    channel=f"import:{batch_id}",
                )
            except Exception:
                # 入队失败：释放占位，避免批次被「幽灵入库」永久锁死
                import_service.end_commit(batch_id)
                raise
        return {"batch_id": batch_id, "status": "committing"}
    except ImportServiceError as e:
        return _err(e)


@router.post("/api/imports/{batch_id}/rollback")
def rollback_import(batch_id: int, body: RollbackRequest):
    try:
        return import_service.rollback_import(batch_id, force=body.force)
    except ImportServiceError as e:
        return _err(e)


@router.get("/api/imports/{batch_id}/errors")
def download_errors(batch_id: int):
    try:
        path = import_service.get_error_report_path(batch_id)
    except ImportServiceError as e:
        return _err(e)
    return FileResponse(
        path,
        media_type="text/csv",
        filename=f"errors_b{batch_id}.csv",
        headers={"Content-Disposition": f'attachment; filename="errors_b{batch_id}.csv"'},
    )


# ── SSE 进度（设计书 §5.5/§6.2）──


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.get("/api/imports/{batch_id}/progress")
async def import_progress(batch_id: int):
    channel = f"import:{batch_id}"
    q = bus.subscribe(channel)

    async def gen():
        try:
            # 快照先行：订阅前的进度不丢失
            try:
                snap = {"id": batch_id, **import_service.get_batch(batch_id)}
            except ImportServiceError:
                # 审查第 2 轮 L1：批次不存在 → 发完 missing 快照即结束。
                # 该批次不会有任务、没有事件，继续挂起只会泄漏连接与订阅。
                yield _sse("snapshot", {"id": batch_id, "status": "missing"})
                return
            yield _sse("snapshot", snap)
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


# ── 模板下载（设计书 §5.7）──

_TEMPLATES = {
    "csv": (
        "question,system,difficulty\n"
        "请简述勾股定理的两种证明思路,你是一位资深数学教师,中等\n"
        "解方程组: 2x+3y=12, x-y=1,,简单\n"
        "比较光合作用的光反应与暗反应阶段,你是一位生物课老师,较难\n"
    ),
    "txt": (
        "请简述勾股定理的两种证明思路\n"
        "解方程组: 2x+3y=12, x-y=1\n"
        "比较光合作用的光反应与暗反应阶段\n"
    ),
    "jsonl": (
        '{"question": "请简述勾股定理的两种证明思路", "system": "你是一位资深数学教师", "difficulty": "中等"}\n'
        '{"question": "解方程组: 2x+3y=12, x-y=1", "difficulty": "简单"}\n'
        '{"question": "比较光合作用的光反应与暗反应阶段", "system": "你是一位生物课老师", "difficulty": "较难"}\n'
    ),
}


@router.get("/api/templates/{fmt}")
def download_template(fmt: str):
    if fmt not in _TEMPLATES:
        return _err(
            ImportServiceError(404, "模板仅支持 csv / txt / jsonl")
        )
    return Response(
        content=_TEMPLATES[fmt].encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="template.{fmt}"'
        },
    )


# 供 create_app 注册异常处理（导入服务异常统一 JSON 化）
__all__ = ["router", "ImportServiceError", "DEDUP_POLICIES", "ERROR_POLICIES"]