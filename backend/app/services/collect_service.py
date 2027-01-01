"""教师模型收集服务 — 设计书 §8。

- 状态机（§8.1）：pending → running → completed / failed；failed → retry → pending。
- 并发（§8.2）：asyncio.Semaphore（默认 8）+ 端点 QPS 限流（最小间隔令牌）。
- 重试（§8.2）：指数退避，最多 max_retries 次（默认 3）；4xx 配置类错误不重试。
- 每次尝试写 CollectionAttempt（保留请求/响应/延迟，设计书 §4.2）。
- 重启恢复（审查报告 §2 决策）：启动时 running → pending（状态恢复），
  由用户确认后重新发起收集（避免未经同意自动产生 API 费用）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass

from sqlalchemy import func, or_, update as sa_update
from sqlmodel import Session, select

from ..config import config
from ..domain.dedup import prompt_hash
from ..domain.teacher_clients import TeacherAPIError, make_teacher_client
from ..infra import secrets
from ..infra.db import get_engine
from ..infra.tasks import runner
from ..models.tables import CollectionAttempt, Project, PromptRecord, utcnow
from . import token_service
from .export_service import get_review

logger = logging.getLogger("distill.collect")

PREVIEW_CHARS = 200  # 列表页 prompt/响应截断长度
ERROR_CHARS = 500  # error_message 截断长度


class CollectServiceError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass
class CollectOptions:
    concurrency: int = 8
    qps: float = 0.0  # 0 = 不限速
    max_retries: int = 3
    timeout_s: float = 120.0
    backoff_base_s: float = 1.0


# 进行中的收集：project_id → 取消事件（stop 用）
# 审查第 2 轮 M4：同步路由跑在 anyio 线程池，check-then-set 非原子
# （检查与 set 之间隔着 DB 查询 + keyring I/O），真并发可双重启动
# → 重复调用教师 API（真金白银）。启动占位统一走带锁的原子操作。
_active_collections: dict[int, asyncio.Event] = {}
_active_lock = threading.Lock()


def is_collection_active(project_id: int) -> bool:
    return project_id in _active_collections


def active_projects() -> list[int]:
    return list(_active_collections)


class RateLimiter:
    """按最小间隔的简单 QPS 限流（审查报告 §2 决策：Semaphore + 最小间隔）。"""

    def __init__(self, qps: float) -> None:
        self._interval = (1.0 / qps) if qps and qps > 0 else 0.0
        self._lock = asyncio.Lock()
        self._next_at = 0.0

    async def acquire(self) -> None:
        if self._interval <= 0:
            return
        async with self._lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            start = max(now, self._next_at)
            self._next_at = start + self._interval
        delay = start - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)


def _request_payload(model: str, system: str | None, prompt: str) -> str:
    """CollectionAttempt 请求留痕（两种客户端的 payload 形状一致）。"""
    messages: list[dict] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    text = json.dumps(
        {"model": model, "messages": messages, "stream": False},
        ensure_ascii=False,
    )
    return text[: config.collect_raw_cap_chars]


# ── 收集执行 ──


async def _run_collection(
    project_id: int,
    record_ids: list[int],
    opts: CollectOptions,
    api_key: str | None,
    cancel_event: asyncio.Event,
    publish,
    transport=None,  # 仅供测试注入 MockTransport
) -> None:
    try:
        with Session(get_engine()) as session:
            project = session.get(Project, project_id)
            if project is None:
                publish({"type": "failed", "message": "项目不存在"})
                return
            teacher_model = project.teacher_model
            client = make_teacher_client(
                project.teacher_endpoint,
                teacher_model,
                api_key,
                opts.timeout_s,
                transport,
                on_usage=token_service.make_recorder("collect", project_id),
            )
            rows = session.exec(
                select(
                    PromptRecord.id,
                    PromptRecord.prompt_text,
                    PromptRecord.system_prompt,
                )
                .where(
                    PromptRecord.id.in_(record_ids),  # type: ignore[attr-defined]
                    PromptRecord.status == "pending",
                )
            ).all()
        records = [(rid, prompt, sysp) for rid, prompt, sysp in rows]
        total = len(records)
        if total == 0:
            publish(
                {"type": "done", "phase": "collect", "success": 0, "failed": 0,
                 "pending_left": 0, "cancelled": False}
            )
            return
        publish({"type": "started", "phase": "collect", "total": total})

        sem = asyncio.Semaphore(opts.concurrency)
        limiter = RateLimiter(opts.qps)
        counters = {"processed": 0, "success": 0, "failed": 0}
        cap = config.collect_raw_cap_chars

        with Session(get_engine()) as session:

            async def worker(rid: int, prompt: str, sysp: str | None) -> None:
                try:
                    await _worker_inner(rid, prompt, sysp)
                except Exception as e:  # 兜底：单条异常不拖垮整批
                    logger.exception("收集 worker 异常 record=%s", rid)
                    rec = session.get(PromptRecord, rid)
                    if rec is not None and rec.status == "running":
                        rec.status = "failed"
                        rec.error_message = f"内部错误: {e}"[:ERROR_CHARS]
                        rec.updated_at = utcnow()
                        session.add(rec)
                        session.commit()

            async def _worker_inner(rid: int, prompt: str, sysp: str | None) -> None:
                if cancel_event.is_set():
                    return
                async with sem:
                    if cancel_event.is_set():
                        return
                    await limiter.acquire()
                    if cancel_event.is_set():
                        return
                    rec = session.get(PromptRecord, rid)
                    if rec is None:
                        return  # 记录已被删除
                    rec.status = "running"
                    rec.updated_at = utcnow()
                    session.add(rec)
                    session.commit()

                    outcome = "failed"
                    # 审查第 2 轮 M3：max_retries=0（API 或环境变量误配）时
                    # range(1,1) 为空 → 记录永久卡 running 且不计任何状态。
                    # 重试次数按「至少尝试 1 次」处理。
                    attempts = max(1, opts.max_retries)
                    for attempt_no in range(1, attempts + 1):
                        t0 = time.monotonic()
                        try:
                            text, raw = await client.complete(sysp, prompt)
                            latency = int((time.monotonic() - t0) * 1000)
                            session.add(
                                CollectionAttempt(
                                    prompt_id=rid,
                                    model=teacher_model,
                                    request_json=_request_payload(
                                        teacher_model, sysp, prompt
                                    ),
                                    response_text=text[:cap],
                                    raw_response_json=raw,
                                    latency_ms=latency,
                                    status="success",
                                )
                            )
                            rec = session.get(PromptRecord, rid)
                            if rec is None:
                                return
                            rec.teacher_response = text
                            rec.status = "completed"
                            rec.error_message = None
                            rec.attempt_count += 1
                            rec.updated_at = utcnow()
                            session.add(rec)
                            session.commit()
                            outcome = "success"
                            break
                        except TeacherAPIError as e:
                            latency = int((time.monotonic() - t0) * 1000)
                            session.add(
                                CollectionAttempt(
                                    prompt_id=rid,
                                    model=teacher_model,
                                    request_json=_request_payload(
                                        teacher_model, sysp, prompt
                                    ),
                                    response_text=None,
                                    raw_response_json=None,
                                    latency_ms=latency,
                                    status="timeout" if e.timeout else "failed",
                                    error=str(e)[:ERROR_CHARS],
                                )
                            )
                            rec = session.get(PromptRecord, rid)
                            if rec is None:
                                return
                            rec.attempt_count += 1
                            rec.updated_at = utcnow()
                            if not e.retryable or attempt_no >= attempts:
                                rec.status = "failed"
                                rec.error_message = str(e)[:ERROR_CHARS]
                                session.add(rec)
                                session.commit()
                                outcome = "failed"
                                break
                            session.add(rec)
                            session.commit()
                            # 指数退避（退避期间可被 stop 打断）
                            delay = opts.backoff_base_s * (2 ** (attempt_no - 1))
                            try:
                                await asyncio.wait_for(
                                    cancel_event.wait(), timeout=delay
                                )
                            except asyncio.TimeoutError:
                                pass
                            if cancel_event.is_set():
                                # 停机/停止：放回 pending，不丢进度
                                rec = session.get(PromptRecord, rid)
                                if rec is not None:
                                    rec.status = "pending"
                                    rec.updated_at = utcnow()
                                    session.add(rec)
                                    session.commit()
                                return

                    counters["processed"] += 1
                    counters[outcome] += 1
                    publish(
                        {
                            "type": "progress",
                            "phase": "collect",
                            "processed": counters["processed"],
                            "total": total,
                            "success": counters["success"],
                            "failed": counters["failed"],
                        }
                    )

            try:
                await asyncio.gather(*(worker(*r) for r in records))
            finally:
                await client.aclose()

        cancelled = cancel_event.is_set()
        with Session(get_engine()) as session:
            pending_left = session.exec(
                select(func.count())
                .select_from(PromptRecord)
                .where(
                    PromptRecord.project_id == project_id,
                    PromptRecord.status == "pending",
                )
            ).one()
        publish(
            {
                "type": "done",
                "phase": "collect",
                "success": counters["success"],
                "failed": counters["failed"],
                "pending_left": pending_left,
                "cancelled": cancelled,
            }
        )
        logger.info(
            "收集完成 project=%s success=%s failed=%s cancelled=%s",
            project_id, counters["success"], counters["failed"], cancelled,
        )
    finally:
        # 身份校验（审查第 2 轮 M4）：只移除本协程注册的 event——
        # 若先结束者的 pop 误删后注册任务的 event，stop 将停不掉仍在运行的任务
        with _active_lock:
            if _active_collections.get(project_id) is cancel_event:
                del _active_collections[project_id]


def start_collection(
    project_id: int,
    opts: CollectOptions | None = None,
    record_ids: list[int] | None = None,
    only_failed: bool = False,
    transport=None,  # 仅供测试注入
) -> dict:
    """校验并启动后台收集；返回 {"project_id", "queued"}。"""
    opts = opts or CollectOptions(
        concurrency=config.collect_concurrency,
        qps=config.collect_qps,
        max_retries=config.collect_max_retries,
        timeout_s=config.collect_request_timeout_s,
        backoff_base_s=config.collect_backoff_base_s,
    )
    with Session(get_engine()) as session:
        project = session.get(Project, project_id)
        if project is None:
            raise CollectServiceError(404, "项目不存在")
        if not project.teacher_model.strip() or not project.teacher_endpoint.strip():
            raise CollectServiceError(
                422, "请先在项目设置中配置教师模型与端点（PATCH /api/projects/{id}）"
            )
        if project_id in _active_collections:
            raise CollectServiceError(409, "该项目已有收集任务在运行")
        if only_failed:
            n = session.exec(
                select(func.count())
                .select_from(PromptRecord)
                .where(
                    PromptRecord.project_id == project_id,
                    PromptRecord.status == "failed",
                )
            ).one()
            if n == 0:
                raise CollectServiceError(409, "没有失败的记录可重试")
            session.exec(
                sa_update(PromptRecord)
                .where(
                    PromptRecord.project_id == project_id,
                    PromptRecord.status == "failed",
                )
                .values(status="pending", updated_at=utcnow())
            )
            session.commit()
        stmt = select(PromptRecord.id).where(
            PromptRecord.project_id == project_id,
            PromptRecord.status == "pending",
        )
        if record_ids:
            stmt = stmt.where(
                PromptRecord.id.in_(record_ids)  # type: ignore[attr-defined]
            )
        ids = session.exec(stmt).all()
        if not ids:
            raise CollectServiceError(409, "没有待收集（pending）的记录")
        # 项目级 Key 优先；缺省回退全局教师 Key（设置页配置，跨项目复用）
        api_key = secrets.get_api_key(project_id) or secrets.get_global_api_key()
        cancel_event = asyncio.Event()
        # 审查第 2 轮 M4：权威占位收敛为带锁原子操作（置于所有 DB/keyring
        # I/O 之后，最小化持锁时间）；前面的检查仅作快速路径。
        with _active_lock:
            if project_id in _active_collections:
                raise CollectServiceError(409, "该项目已有收集任务在运行")
            _active_collections[project_id] = cancel_event

    try:
        runner.submit_coro(
            lambda publish: _run_collection(
                project_id, ids, opts, api_key, cancel_event, publish, transport
            ),
            channel=f"collect:{project_id}",
        )
    except Exception:
        # 入队失败：释放占位，避免项目被「幽灵收集」永久锁死
        with _active_lock:
            if _active_collections.get(project_id) is cancel_event:
                del _active_collections[project_id]
        raise
    return {"project_id": project_id, "queued": len(ids)}


def stop_collection(project_id: int) -> dict:
    ev = _active_collections.get(project_id)
    if ev is None:
        raise CollectServiceError(409, "该项目没有正在运行的收集任务")
    ev.set()
    return {"ok": True, "stopping": True}


def recover_interrupted() -> dict:
    """启动恢复（设计书 §8.2 / 审查报告 §2 决策）：running → pending。"""
    with Session(get_engine()) as session:
        rows = session.exec(
            select(PromptRecord.id, PromptRecord.project_id).where(
                PromptRecord.status == "running"
            )
        ).all()
        by_project: dict[int, int] = {}
        for _rid, pid in rows:
            by_project[pid] = by_project.get(pid, 0) + 1
        if rows:
            session.exec(
                sa_update(PromptRecord)
                .where(PromptRecord.status == "running")
                .values(status="pending", updated_at=utcnow())
            )
            session.commit()
    if rows:
        logger.info("重启恢复：%s 条 running 记录重置为 pending %s", len(rows), by_project)
    return {"reset": len(rows), "projects": by_project}


# ── 记录查询与录入 ──


def record_brief(r: PromptRecord) -> dict:
    rv = get_review(r)
    return {
        "id": r.id,
        "batch_id": r.batch_id,
        "status": r.status,
        "prompt_preview": r.prompt_text[:PREVIEW_CHARS],
        "prompt_chars": len(r.prompt_text),
        "has_system": bool(r.system_prompt),
        "response_preview": (r.teacher_response or "")[:PREVIEW_CHARS],
        "response_chars": len(r.teacher_response or ""),
        "error_message": r.error_message,
        "attempt_count": r.attempt_count,
        "source_file": r.source_file,
        "source_row": r.source_row,
        "review": rv,  # None=未抽检；{"approved": bool, ...}=已标记
        "updated_at": r.updated_at.isoformat() if r.updated_at else None,
    }


def record_detail(r: PromptRecord) -> dict:
    return {
        **record_brief(r),
        "prompt_text": r.prompt_text,
        "system_prompt": r.system_prompt,
        "teacher_response": r.teacher_response,
        "metadata_json": r.metadata_json,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _like_escape(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


REVIEW_FILTERS = ("approved", "rejected", "unreviewed")


def _review_cond(review: str):
    """按抽检状态过滤（metadata_json._review.approved，SQLite JSON1）。"""
    approved = func.json_extract(PromptRecord.metadata_json, "$._review.approved")
    valid = func.json_valid(PromptRecord.metadata_json) == 1
    if review == "approved":
        return valid & (approved == 1)
    if review == "rejected":
        return valid & (approved == 0)
    # unreviewed：metadata 非法/缺失 或 _review.approved 为 NULL
    return or_(func.json_valid(PromptRecord.metadata_json) == 0, approved.is_(None))


def list_records(
    project_id: int,
    status: str | None = None,
    q: str | None = None,
    batch_id: int | None = None,
    review: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    if review and review not in REVIEW_FILTERS:
        raise CollectServiceError(
            422, f"review 须为 {'/'.join(REVIEW_FILTERS)}"
        )
    with Session(get_engine()) as session:
        if session.get(Project, project_id) is None:
            raise CollectServiceError(404, "项目不存在")
        conds = [PromptRecord.project_id == project_id]
        if status:
            conds.append(PromptRecord.status == status)
        if batch_id is not None:
            conds.append(PromptRecord.batch_id == batch_id)
        if review:
            conds.append(_review_cond(review))
        if q:
            conds.append(
                PromptRecord.prompt_text.like(f"%{_like_escape(q)}%", escape="\\")
            )
        total = session.exec(
            select(func.count()).select_from(PromptRecord).where(*conds)
        ).one()
        rows = session.exec(
            select(PromptRecord)
            .where(*conds)
            .order_by(PromptRecord.id.desc())  # type: ignore[attr-defined]
            .limit(limit)
            .offset(offset)
        ).all()
        return {
            "records": [record_brief(r) for r in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        }


def get_record(record_id: int) -> dict:
    with Session(get_engine()) as session:
        r = session.get(PromptRecord, record_id)
        if r is None:
            raise CollectServiceError(404, "记录不存在")
        attempts = session.exec(
            select(CollectionAttempt)
            .where(CollectionAttempt.prompt_id == record_id)  # type: ignore[attr-defined]
            .order_by(CollectionAttempt.id.desc())  # type: ignore[attr-defined]
            .limit(20)
        ).all()
        return {
            "record": record_detail(r),
            "attempts": [
                {
                    "id": a.id,
                    "model": a.model,
                    "status": a.status,
                    "error": a.error,
                    "latency_ms": a.latency_ms,
                    "response_preview": (a.response_text or "")[:PREVIEW_CHARS],
                    "created_at": a.created_at.isoformat() if a.created_at else None,
                }
                for a in attempts
            ],
        }


def create_record(project_id: int, prompt: str, system_prompt: str | None) -> dict:
    """单条提示录入（设计书 §1.2 / 审查报告 §2 决策）：直接建 pending 记录。"""
    prompt = (prompt or "").strip()
    if not prompt:
        raise CollectServiceError(422, "prompt 不能为空")
    if len(prompt) > config.max_prompt_chars:
        raise CollectServiceError(
            422, f"prompt 超过上限 {config.max_prompt_chars} 字符"
        )
    with Session(get_engine()) as session:
        if session.get(Project, project_id) is None:
            raise CollectServiceError(404, "项目不存在")
        h = prompt_hash(prompt)
        existing = session.exec(
            select(PromptRecord).where(
                PromptRecord.project_id == project_id,
                PromptRecord.prompt_hash == h,
            )
        ).first()
        if existing is not None:
            raise CollectServiceError(
                409, f"相同 prompt 已存在（记录 #{existing.id}）"
            )
        r = PromptRecord(
            project_id=project_id,
            batch_id=None,
            prompt_text=prompt,
            prompt_hash=h,
            system_prompt=(system_prompt or "").strip() or None,
            metadata_json="{}",
            status="pending",
        )
        session.add(r)
        session.commit()
        session.refresh(r)
        return record_detail(r)


def retry_record(record_id: int, transport=None) -> dict:
    """单条重试（设计书 §6.3）：failed → pending 并入队收集。"""
    with Session(get_engine()) as session:
        r = session.get(PromptRecord, record_id)
        if r is None:
            raise CollectServiceError(404, "记录不存在")
        if r.status not in ("failed", "pending"):
            raise CollectServiceError(
                409, f"当前状态 {r.status} 不可重试（仅 failed/pending）"
            )
        if r.status == "pending":
            raise CollectServiceError(409, "记录已在收集队列中")
        r.status = "pending"
        r.error_message = None
        r.updated_at = utcnow()
        session.add(r)
        session.commit()
        project_id = r.project_id
    result = start_collection(project_id, record_ids=[record_id], transport=transport)
    return {"record_id": record_id, **result}