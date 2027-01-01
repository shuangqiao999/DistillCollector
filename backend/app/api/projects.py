"""项目管理 API — 设计书 §6.1。

补充（审查报告 §2.4）：PATCH 用于教师模型配置（§1.2「教师模型配置」）；
api_key 只写不读回（响应永不包含，存储见 infra/secrets.py）。
"""
from __future__ import annotations

import shutil

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete as sa_delete
from sqlalchemy import func
from sqlmodel import Session, select

from ..config import config
from ..domain.teacher_clients import normalize_endpoint
from ..infra import secrets
from ..infra.db import get_session
from ..models.tables import (
    CollectionAttempt,
    ExportJob,
    ImportBatch,
    Project,
    PromptRecord,
    QgenJob,
    TokenUsage,
    utcnow,
)

router = APIRouter(prefix="/api/projects", tags=["projects"])


# ── 请求模型 ──


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    teacher_model: str = ""
    teacher_endpoint: str = ""
    student_model: str | None = None
    api_key: str | None = None  # 只写：存储后响应不返回


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    teacher_model: str | None = None
    teacher_endpoint: str | None = None
    student_model: str | None = None
    api_key: str | None = None  # 只写；空字符串 = 清除


# ── 序列化 ──


def _iso(dt: object) -> str:
    """UTC ISO8601，统一 Z 后缀（前端按本地时区展示）。"""
    from datetime import timezone

    aware = dt  # type: ignore[assignment]
    if aware.tzinfo is None:  # type: ignore[union-attr]
        from datetime import timedelta

        aware = aware.replace(tzinfo=timezone(timedelta(0)))  # type: ignore[union-attr]
    return aware.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")  # type: ignore[union-attr]


def project_dict(p: Project) -> dict:
    """对外项目字典（绝不含 api_key）。"""
    return {
        "id": p.id,
        "name": p.name,
        "description": p.description,
        "teacher_model": p.teacher_model,
        "teacher_endpoint": p.teacher_endpoint,
        "student_model": p.student_model,
        "has_api_key": secrets.get_api_key(p.id) is not None,
        "created_at": _iso(p.created_at),
        "updated_at": _iso(p.updated_at),
    }


def _stats(session: Session, project_id: int) -> dict:
    rows = session.exec(
        select(PromptRecord.status, func.count())
        .where(PromptRecord.project_id == project_id)
        .group_by(PromptRecord.status)
    ).all()
    by_status = {s: c for s, c in rows}
    return {"total": sum(by_status.values()), **by_status}


def _get_or_404(session: Session, project_id: int) -> Project:
    p = session.get(Project, project_id)
    if p is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    return p


# ── 路由 ──


@router.get("")
def list_projects(session: Session = Depends(get_session)) -> dict:
    items = session.exec(select(Project).order_by(Project.created_at.desc())).all()
    return {
        "projects": [
            {**project_dict(p), "stats": _stats(session, p.id)} for p in items
        ]
    }


@router.post("", status_code=201)
def create_project(body: ProjectCreate, session: Session = Depends(get_session)):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="项目名称不能为空")
    p = Project(
        name=name,
        description=body.description,
        teacher_model=body.teacher_model,
        teacher_endpoint=normalize_endpoint(body.teacher_endpoint),
        student_model=body.student_model,
    )
    session.add(p)
    session.commit()
    session.refresh(p)
    if body.api_key:
        secrets.set_api_key(p.id, body.api_key)
    return {"project": project_dict(p)}


@router.get("/{project_id}")
def get_project(project_id: int, session: Session = Depends(get_session)) -> dict:
    p = _get_or_404(session, project_id)
    return {"project": project_dict(p), "stats": _stats(session, project_id)}


@router.patch("/{project_id}")
def patch_project(
    project_id: int, body: ProjectPatch, session: Session = Depends(get_session)
):
    p = _get_or_404(session, project_id)
    for field_name in ("name", "description", "teacher_model", "teacher_endpoint"):
        v = getattr(body, field_name)
        if v is not None:
            if field_name == "name":
                # 审查第 2 轮 L5：strip 后为空与 POST 的 422 语义对齐
                v = v.strip()
                if not v:
                    raise HTTPException(status_code=422, detail="项目名称不能为空")
                setattr(p, field_name, v)
            elif field_name == "teacher_endpoint":
                # 审查第 2 轮 L4：无 scheme 端点（如 localhost:11434/api/chat）
                # 会让 urlparse 误判，收集时抛未分类异常 → 保存时补全 http://
                v = v.strip()
                setattr(p, field_name, normalize_endpoint(v))
            else:
                setattr(p, field_name, v)
    if body.student_model is not None:
        p.student_model = body.student_model
    if body.api_key is not None:
        if body.api_key:
            secrets.set_api_key(p.id, body.api_key)
        else:
            secrets.delete_api_key(p.id)
    p.updated_at = utcnow()
    session.add(p)
    session.commit()
    session.refresh(p)
    return {"project": project_dict(p)}


@router.delete("/{project_id}")
def delete_project(project_id: int, session: Session = Depends(get_session)) -> dict:
    """级联删除：attempts → records → batches（含留存文件）→ exports（含产物）。"""
    p = _get_or_404(session, project_id)

    record_ids = session.exec(
        select(PromptRecord.id).where(PromptRecord.project_id == project_id)
    ).all()
    attempts_deleted = 0
    for rid in record_ids:
        attempts_deleted += session.exec(
            select(func.count())
            .select_from(CollectionAttempt)
            .where(CollectionAttempt.prompt_id == rid)
        ).one()
        session.exec(sa_delete(CollectionAttempt).where(CollectionAttempt.prompt_id == rid))
    session.exec(sa_delete(PromptRecord).where(PromptRecord.project_id == project_id))

    batches = session.exec(
        select(ImportBatch).where(ImportBatch.project_id == project_id)
    ).all()
    batches_deleted = len(batches)
    session.exec(sa_delete(ImportBatch).where(ImportBatch.project_id == project_id))

    exports = session.exec(
        select(ExportJob).where(ExportJob.project_id == project_id)
    ).all()
    exports_deleted = len(exports)
    session.exec(sa_delete(ExportJob).where(ExportJob.project_id == project_id))

    # AI 出题任务（外键引用 project.id，foreign_keys=ON 下必须显式清理）
    qgen_deleted = session.exec(
        select(func.count()).select_from(QgenJob).where(QgenJob.project_id == project_id)
    ).one()
    session.exec(sa_delete(QgenJob).where(QgenJob.project_id == project_id))

    # token 用量计量行（同项目清理；全局统计随之少掉该项目贡献）
    tokens_deleted = session.exec(
        select(func.count()).select_from(TokenUsage).where(TokenUsage.project_id == project_id)
    ).one()
    session.exec(sa_delete(TokenUsage).where(TokenUsage.project_id == project_id))

    # 文件清理（审查第 2 轮 L7）：原实现对 output_path（目录）用 Path.unlink
    # 抛 IsADirectoryError 被吞 → 导出 JSONL 全部残留；preview sidecar 也
    # 从不清理。改为目录级 rmtree：uploads/{pid}（留存文件/预览/错误报告）、
    # exports/{pid}（产物/manifest）与 qgen/{pid}（出题 CSV）整体移除。
    for d in (
        config.uploads_dir / str(project_id),
        config.exports_dir / str(project_id),
        config.data_dir / "qgen" / str(project_id),
    ):
        shutil.rmtree(d, ignore_errors=True)

    secrets.delete_api_key(project_id)
    session.delete(p)
    session.commit()
    return {
        "ok": True,
        "deleted": {
            "records": len(record_ids),
            "attempts": attempts_deleted,
            "batches": batches_deleted,
            "exports": exports_deleted,
            "qgen": qgen_deleted,
            "tokens": tokens_deleted,
        },
    }