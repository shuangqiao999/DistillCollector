"""Token 用量统计服务 — append-only 计量（参照 Memora v0.14.0 token_store）。

每次教师/裁判/出题模型调用记一行（场景、项目、模型、输入/输出/合计/
思考 tokens），供前端「用量」页展示。纯本机计量元数据，不含题目/回答
内容；服务未上报 usage 时调用次数必记、tokens 记 0。

场景（scene）：
- collect     教师模型收集
- judge       导出质量裁判评分
- qgen_plan   AI 出题 · 需求解析
- qgen_batch  AI 出题 · 分批生成
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlmodel import Session, select

from ..infra.db import get_engine
from ..models.tables import TokenUsage

logger = logging.getLogger("distill.usage")

SCENES = ("collect", "judge", "qgen_plan", "qgen_batch")


def _to_int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def record(
    scene: str,
    project_id: int | None,
    usage: dict,
) -> None:
    """追加一条用量记录（客户端 on_usage 钩子调用；旁路，失败不抛出）。"""
    if scene not in SCENES:
        scene = "collect" if scene is None else str(scene)[:32]
    prompt = _to_int(usage.get("prompt_tokens"))
    completion = _to_int(usage.get("completion_tokens"))
    total = _to_int(usage.get("total_tokens")) or prompt + completion
    reasoning = min(_to_int(usage.get("reasoning_tokens")), completion)
    try:
        with Session(get_engine()) as session:
            session.add(
                TokenUsage(
                    project_id=project_id,
                    scene=str(scene or "unknown")[:32],
                    model=str(usage.get("model") or "")[:100],
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    total_tokens=total,
                    reasoning_tokens=reasoning,
                )
            )
            session.commit()
    except Exception:  # noqa: BLE001 — 计量失败绝不影响主流程
        logger.warning("token 用量写入失败", exc_info=True)


def make_recorder(scene: str, project_id: int | None):
    """构造客户端 on_usage 回调（绑定场景与项目；模型名来自客户端上报）。"""

    def _rec(usage: dict) -> None:
        record(scene, project_id, usage if isinstance(usage, dict) else {})

    return _rec


_AGG = (
    func.count().label("calls"),
    func.coalesce(func.sum(TokenUsage.prompt_tokens), 0).label("prompt_tokens"),
    func.coalesce(func.sum(TokenUsage.completion_tokens), 0).label(
        "completion_tokens"
    ),
    func.coalesce(func.sum(TokenUsage.total_tokens), 0).label("total_tokens"),
    func.coalesce(func.sum(TokenUsage.reasoning_tokens), 0).label(
        "reasoning_tokens"
    ),
)


def summary(days: int = 30, recent_limit: int = 50) -> dict:
    """聚合视图：总计（全史）+ 按场景 + 按天（近 N 天）+ 最近明细。

    无记录时 totals 全零（前端据此渲染空态）。
    """
    days = max(1, min(days, 365))
    recent_limit = max(1, min(recent_limit, 200))
    with Session(get_engine()) as session:
        row = session.exec(select(*_AGG)).one()
        totals = {
            "calls": int(row.calls),
            "prompt_tokens": int(row.prompt_tokens),
            "completion_tokens": int(row.completion_tokens),
            "total_tokens": int(row.total_tokens),
            "reasoning_tokens": int(row.reasoning_tokens),
        }
        scenes = [
            dict(r._mapping)
            for r in session.exec(
                select(
                    TokenUsage.scene, *_AGG
                ).group_by(TokenUsage.scene)  # type: ignore[arg-type]
                .order_by(func.sum(TokenUsage.total_tokens).desc())  # type: ignore[arg-type]
            ).all()
        ]
        cutoff = (datetime.now() - timedelta(days=days - 1)).date().isoformat()
        daily = [
            dict(r._mapping)
            for r in session.exec(
                select(
                    func.strftime("%Y-%m-%d", TokenUsage.created_at).label("date"),
                    *_AGG,
                )
                .where(func.strftime("%Y-%m-%d", TokenUsage.created_at) >= cutoff)
                .group_by("date")  # type: ignore[arg-type]
                .order_by("date")  # type: ignore[arg-type]
            ).all()
        ]
        recent_rows = session.exec(
            select(TokenUsage)
            .order_by(TokenUsage.id.desc())  # type: ignore[attr-defined]
            .limit(recent_limit)
        ).all()
        recent = [
            {
                "id": r.id,
                "project_id": r.project_id,
                "scene": r.scene,
                "model": r.model,
                "prompt_tokens": r.prompt_tokens,
                "completion_tokens": r.completion_tokens,
                "total_tokens": r.total_tokens,
                "reasoning_tokens": r.reasoning_tokens,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in recent_rows
        ]
    return {"totals": totals, "scenes": scenes, "daily": daily, "recent": recent}