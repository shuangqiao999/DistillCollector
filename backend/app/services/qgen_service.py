"""AI 出题生成服务 — 题集来源扩展：自然语言 → 教师模型出题 → CSV → 自动入库。

流程（设计书 §5.7 扩展）：
  1. parse_request（同步单次调用）：自然语言 → 结构化出题计划（用户可编辑确认）
  2. create_qgen → run_qgen（后台线程）：分批调用教师模型出题（批间防重复样例
     + prompt_hash 双重去重）→ 逐批写 CSV（取消/中断保留已完成部分）
  3. auto_import：生成文件走标准导入管线入库（create_import inline 解析 +
     run_commit），原始自然语言需求随 QgenJob 留痕——最终导出 manifest 可追溯。

Key 解析与收集一致：项目 Key → 全局 Key。项目未配置教师模型 → 422。
"""
from __future__ import annotations

import asyncio
import csv as csv_mod
import json
import logging
from datetime import datetime
from pathlib import Path

from sqlmodel import Session, select

from ..config import config
from ..domain.dedup import prompt_hash
from ..domain.question_gen import (
    BATCH_SIZE,
    MAX_TOTAL,
    BATCH_SYSTEM,
    PLAN_PROMPT_TEMPLATE,
    PLAN_SYSTEM,
    allocate_counts,
    build_batch_prompt,
    parse_plan,
    parse_questions,
)
from ..domain.teacher_clients import (
    TeacherAPIError,
    make_teacher_client,
    normalize_endpoint,
)
from ..infra import secrets
from ..infra.db import get_engine
from ..infra.tasks import runner
from ..models.tables import Project, PromptRecord, QgenJob
from . import import_service
from . import token_service

logger = logging.getLogger("distill.qgen")


class QgenServiceError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# ── 计划校验/归一化 ──


def normalize_plan(raw: dict) -> dict:
    """校验并归一化出题计划（模型输出或用户编辑后的确认卡片）。"""
    if not isinstance(raw, dict):
        raise QgenServiceError(422, "出题计划格式无效")

    # 总数：缺失/非法回退 50（确认卡片可编辑）；超上限明确拒绝（分多次任务）
    try:
        total = int(raw.get("total") or 0)
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        total = 50
    if total > MAX_TOTAL:
        raise QgenServiceError(
            422, f"单次任务上限 {MAX_TOTAL} 题，请拆分多次生成（当前 {total}）"
        )

    subject = str(raw.get("subject") or "").strip()[:100] or "综合"
    style = str(raw.get("style") or "").strip()[:200]
    extra = str(raw.get("extra") or "").strip()[:1000]

    # 知识点：去空名、同名合并计数、上限 50 个
    topics: list[dict] = []
    tmap: dict[str, int] = {}
    for t in raw.get("topics") or []:
        if not isinstance(t, dict):
            continue
        name = str(t.get("name") or "").strip()[:100]
        if not name:
            continue
        try:
            count = max(0, int(t.get("count") or 0))
        except (TypeError, ValueError):
            count = 0
        tmap[name] = tmap.get(name, 0) + count
    for name, count in tmap.items():
        topics.append({"name": name, "count": count})
        if len(topics) >= 50:
            break

    # 难度权重：缺失/非法回退默认；全零 → 默认
    difficulty = {"易": 30, "中": 50, "难": 20}
    raw_diff = raw.get("difficulty")
    if isinstance(raw_diff, dict):
        for k in ("易", "中", "难"):
            v = raw_diff.get(k)
            try:
                iv = int(v)
            except (TypeError, ValueError):
                continue
            if iv >= 0:
                difficulty[k] = iv
    if sum(difficulty.values()) <= 0:
        difficulty = {"易": 30, "中": 50, "难": 20}

    return {
        "total": total,
        "subject": subject,
        "style": style,
        "extra": extra,
        "topics": topics,
        "difficulty": difficulty,
    }


# ── 阶段一：需求解析（同步）──


def parse_request(project_id: int, request_text: str, transport=None) -> dict:
    """教师模型把自然语言需求解析为出题计划（单次调用；前端长超时）。"""
    text = (request_text or "").strip()
    if len(text) < 2:
        raise QgenServiceError(422, "请输入出题需求（如：生成 100 道高中数学解答题）")
    if len(text) > 4000:
        raise QgenServiceError(422, "需求描述过长（上限 4000 字）")

    with Session(get_engine()) as session:
        project = session.get(Project, project_id)
        if project is None:
            raise QgenServiceError(404, "项目不存在")
        endpoint = normalize_endpoint(project.teacher_endpoint)
        model = (project.teacher_model or "").strip()
        if not endpoint or not model:
            raise QgenServiceError(
                422, "出题需要教师模型：请先在项目设置中配置教师模型接入点"
            )
        api_key = secrets.get_api_key(project_id) or secrets.get_global_api_key() or ""

    async def _call() -> str:
        client = make_teacher_client(
            endpoint,
            model,
            api_key or None,
            None,
            transport,
            on_usage=token_service.make_recorder("qgen_plan", project_id),
        )
        try:
            out, _ = await client.complete(
                PLAN_SYSTEM, PLAN_PROMPT_TEMPLATE.format(request=text)
            )
            return out
        finally:
            await client.aclose()

    try:
        resp = asyncio.run(_call())
    except TeacherAPIError as e:
        raise QgenServiceError(502, f"教师模型调用失败：{e}") from e
    except Exception as e:  # noqa: BLE001
        raise QgenServiceError(502, f"教师模型调用失败：{e}") from e

    plan = parse_plan(resp)
    if plan is None:
        raise QgenServiceError(
            502, f"模型响应无法解析为出题计划，请重试或简化描述：{resp[:120]!r}"
        )
    return normalize_plan(plan)


# ── 任务创建/查询/取消 ──


def _qgen_dir(project_id: int, job_id: int) -> Path:
    d = config.data_dir / "qgen" / str(project_id) / f"qgen_{job_id}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def job_dict(j: QgenJob) -> dict:
    try:
        plan = json.loads(j.plan_json or "{}")
    except json.JSONDecodeError:
        plan = {}
    return {
        "id": j.id,
        "project_id": j.project_id,
        "status": j.status,
        "request_text": j.request_text,
        "plan": plan,
        "total_planned": j.total_planned,
        "generated": j.generated,
        "dup_dropped": j.dup_dropped,
        "failed_batches": j.failed_batches,
        "model": j.model,
        "has_csv": bool(j.csv_path and Path(j.csv_path).exists()),
        "batch_id": j.batch_id,
        "error": j.error,
        "created_at": j.created_at.isoformat() if j.created_at else None,
    }


def create_qgen(
    project_id: int,
    request_text: str,
    plan_raw: dict,
    auto_import: bool = True,
    concurrency: int = 2,
) -> dict:
    """创建出题任务（202 语义由 API 层承载）；同项目同时只允许一个运行任务。"""
    plan = normalize_plan(plan_raw)
    with Session(get_engine()) as session:
        project = session.get(Project, project_id)
        if project is None:
            raise QgenServiceError(404, "项目不存在")
        endpoint = normalize_endpoint(project.teacher_endpoint)
        model = (project.teacher_model or "").strip()
        if not endpoint or not model:
            raise QgenServiceError(
                422, "出题需要教师模型：请先在项目设置中配置教师模型接入点"
            )
        running = session.exec(
            select(QgenJob).where(
                QgenJob.project_id == project_id, QgenJob.status == "running"
            )
        ).first()
        if running is not None:
            raise QgenServiceError(
                409, f"项目已有出题任务在运行（#{running.id}），请等待完成或先取消"
            )
        job = QgenJob(
            project_id=project_id,
            request_text=(request_text or "").strip()[:4000],
            plan_json=json.dumps(plan, ensure_ascii=False),
            status="running",
            total_planned=plan["total"],
            model=model,
        )
        session.add(job)
        session.commit()
        session.refresh(job)
        job_id = job.id or 0
        out = job_dict(job)

    runner.submit(
        run_qgen, job_id, auto_import, concurrency, channel=f"qgen:{job_id}"
    )
    return out


def list_qgen(project_id: int) -> list[dict]:
    with Session(get_engine()) as session:
        if session.get(Project, project_id) is None:
            raise QgenServiceError(404, "项目不存在")
        jobs = session.exec(
            select(QgenJob)
            .where(QgenJob.project_id == project_id)
            .order_by(QgenJob.created_at.desc())  # type: ignore[attr-defined]
        ).all()
        return [job_dict(j) for j in jobs]


def get_qgen(job_id: int) -> dict:
    with Session(get_engine()) as session:
        job = session.get(QgenJob, job_id)
        if job is None:
            raise QgenServiceError(404, "出题任务不存在")
        return job_dict(job)


def cancel_qgen(job_id: int) -> dict:
    """请求取消：worker 在批次边界感知；已完成部分保留（CSV 可下载）。"""
    with Session(get_engine()) as session:
        job = session.get(QgenJob, job_id)
        if job is None:
            raise QgenServiceError(404, "出题任务不存在")
        if job.status != "running":
            raise QgenServiceError(409, f"任务已是 {job.status} 状态，无法取消")
        job.status = "cancelled"
        session.add(job)
        session.commit()
        return {"ok": True, "job_id": job_id, "status": "cancelled"}


def get_qgen_csv_path(job_id: int) -> Path:
    with Session(get_engine()) as session:
        job = session.get(QgenJob, job_id)
        if job is None:
            raise QgenServiceError(404, "出题任务不存在")
        path = Path(job.csv_path or "")
        if not job.csv_path or not path.is_file():
            raise QgenServiceError(404, "无生成文件（任务未产出题目或尚未完成）")
        return path


# ── 批次规划 ──


def _build_batches(plan: dict) -> list[dict]:
    """把总题数切分为批次并计算每批的难度/知识点配额（最大余数法精确分配）。"""
    total = int(plan["total"])
    diff_w = plan.get("difficulty") or {"易": 30, "中": 50, "难": 20}
    topics = plan.get("topics") or []
    tweights = {t["name"]: t["count"] for t in topics if t.get("count", 0) > 0}

    batches: list[dict] = []
    remaining = total
    while remaining > 0:
        size = min(BATCH_SIZE, remaining)
        dcounts = allocate_counts(size, {k: diff_w.get(k, 0) for k in ("易", "中", "难")})
        if tweights:
            tcounts = allocate_counts(size, tweights)
            topic_names = [(n, c) for n, c in tcounts.items() if c > 0]
            if not topic_names:  # 配额全被挤到 0 的兜底
                topic_names = [(next(iter(tweights)), size)]
        else:
            topic_names = [("综合", size)]
        batches.append(
            {
                "batch_size": size,
                "n_easy": dcounts.get("易", 0),
                "n_mid": dcounts.get("中", 0),
                "n_hard": dcounts.get("难", 0),
                "topic_names": topic_names,
            }
        )
        remaining -= size
    return batches


def _is_cancelled(job_id: int) -> bool:
    with Session(get_engine()) as session:
        job = session.get(QgenJob, job_id)
        return job is None or job.status != "running"


# ── 阶段二+三：后台执行 ──


def run_qgen(
    job_id: int,
    auto_import: bool,
    concurrency: int = 2,
    publish=None,
    transport=None,
) -> None:
    """后台出题任务（线程池）：分批生成 → CSV →（可选）自动入库。"""
    with Session(get_engine()) as session:
        job = session.get(QgenJob, job_id)
        if job is None:
            return
        project = session.get(Project, job.project_id)
        if project is None:
            return
        plan = json.loads(job.plan_json or "{}")
        endpoint = normalize_endpoint(project.teacher_endpoint)
        model = project.teacher_model
        project_id = job.project_id
        api_key = secrets.get_api_key(project_id) or secrets.get_global_api_key() or ""

    if not endpoint or not model:
        _fail_job(job_id, "项目教师模型配置缺失，无法出题")
        if publish:
            publish({"type": "failed", "message": "项目教师模型配置缺失"})
        return

    batches = _build_batches(plan)
    out_dir = _qgen_dir(project_id, job_id)
    csv_path = out_dir / "questions.csv"

    # 项目内既有题目 hash（生成期去重基准；批内+跨批由 seen 集合覆盖）
    with Session(get_engine()) as session:
        existing = set(
            session.exec(
                select(PromptRecord.prompt_hash).where(
                    PromptRecord.project_id == project_id
                )
            ).all()
        )
    seen: set[str] = set(existing)

    counters = {"generated": 0, "dup": 0, "failed_batches": 0, "done_batches": 0}
    samples: list[str] = []  # 批间防重复样例（最近 N 条）

    async def main() -> None:
        client = make_teacher_client(
            endpoint,
            model,
            api_key or None,
            None,
            transport,
            on_usage=token_service.make_recorder("qgen_batch", project_id),
        )
        sem = asyncio.Semaphore(max(1, min(concurrency, 4)))
        f = open(csv_path, "w", encoding="utf-8-sig", newline="")
        w = csv_mod.writer(f)
        w.writerow(["question", "difficulty", "topic"])

        def _progress() -> None:
            if publish:
                publish(
                    {
                        "type": "progress",
                        "phase": "generate",
                        "done_batches": counters["done_batches"],
                        "total_batches": len(batches),
                        "generated": counters["generated"],
                        "dup_dropped": counters["dup"],
                        "failed_batches": counters["failed_batches"],
                    }
                )

        async def one(idx: int, quotas: dict) -> None:
            if _is_cancelled(job_id):
                return
            async with sem:
                if _is_cancelled(job_id):
                    return
                prompt = build_batch_prompt(
                    plan=plan,
                    batch_index=idx + 1,
                    batch_total=len(batches),
                    quotas=quotas,
                    avoid=list(samples),
                )
                items: list[dict] | None = None
                for attempt in (1, 2):
                    try:
                        text, _ = await client.complete(BATCH_SYSTEM, prompt)
                        items = parse_questions(text)
                        if items is None:
                            raise TeacherAPIError(
                                f"出题响应无法解析: {text[:120]!r}", retryable=False
                            )
                        break
                    except TeacherAPIError as e:
                        if not e.retryable or attempt == 2:
                            break
                        await asyncio.sleep(0.5)
                    except Exception:  # noqa: BLE001 — 单批失败不中断整任务
                        break
                if items is None:
                    counters["failed_batches"] += 1
                    counters["done_batches"] += 1
                    logger.warning("出题批次 %s 失败 job=%s", idx + 1, job_id)
                    _progress()
                    return
                kept = 0
                for it in items:
                    if kept >= quotas["batch_size"]:
                        break
                    h = prompt_hash(it["question"])
                    if h in seen:
                        counters["dup"] += 1
                        continue
                    seen.add(h)
                    w.writerow([it["question"], it["difficulty"], it["topic"]])
                    samples.append(it["question"])
                    counters["generated"] += 1
                    kept += 1
                f.flush()  # 边生成边落盘：取消/中断保留已完成部分
                counters["done_batches"] += 1
                _progress()

        try:
            await asyncio.gather(*(one(i, b) for i, b in enumerate(batches)))
        finally:
            f.close()
            await client.aclose()

    try:
        asyncio.run(main())
    except Exception as e:  # noqa: BLE001
        logger.exception("出题任务异常 job=%s", job_id)
        _fail_job(job_id, f"出题任务异常: {e}")
        if publish:
            publish({"type": "failed", "message": f"出题任务异常: {e}"})
        return

    # 终态判定（cancelled 由取消端点先行置位，不覆盖）
    with Session(get_engine()) as session:
        job = session.get(QgenJob, job_id)
        if job is None or job.status != "running":
            return  # 已取消：保留部分 CSV，状态不动
        job.generated = counters["generated"]
        job.dup_dropped = counters["dup"]
        job.failed_batches = counters["failed_batches"]
        job.csv_path = str(csv_path)
        if counters["generated"] == 0:
            job.status = "failed"
            job.error = (
                "没有成功生成任何题目"
                + (
                    f"（{counters['failed_batches']} 个批次全部失败）"
                    if counters["failed_batches"]
                    else "（可能与已有题目全部重复）"
                )
            )
        else:
            job.status = "completed"
        session.add(job)
        session.commit()
        status = job.status
        error = job.error

    if status == "failed":
        if publish:
            publish({"type": "failed", "message": error or "出题失败"})
        return

    batch_id: int | None = None
    if auto_import and status == "completed":
        try:
            batch_id = _auto_import(
                project_id, csv_path, plan, counters["generated"], publish
            )
            with Session(get_engine()) as session:
                job = session.get(QgenJob, job_id)
                if job is not None:
                    job.batch_id = batch_id
                    session.add(job)
                    session.commit()
        except Exception as e:  # noqa: BLE001 — 导入失败不影响 CSV 产物
            logger.warning("AI 出题自动导入失败 job=%s: %s", job_id, e)
            with Session(get_engine()) as session:
                job = session.get(QgenJob, job_id)
                if job is not None:
                    job.error = f"自动导入失败（CSV 已生成，可手动导入）: {e}"
                    session.add(job)
                    session.commit()

    if publish:
        publish(
            {
                "type": "done",
                "status": status,
                "generated": counters["generated"],
                "dup_dropped": counters["dup"],
                "failed_batches": counters["failed_batches"],
                "batch_id": batch_id,
            }
        )
    logger.info(
        "AI 出题完成 job=%s generated=%s dup=%s failed_batches=%s batch=%s",
        job_id, counters["generated"], counters["dup"],
        counters["failed_batches"], batch_id,
    )


def _fail_job(job_id: int, message: str) -> None:
    with Session(get_engine()) as session:
        job = session.get(QgenJob, job_id)
        if job is not None and job.status == "running":
            job.status = "failed"
            job.error = message
            session.add(job)
            session.commit()


# ── 自动入库（复用标准导入管线，保证去重/回滚/批次留痕一致）──


def _auto_import(
    project_id: int,
    csv_path: Path,
    plan: dict,
    generated: int,
    publish=None,
) -> int:
    """生成的 CSV 走 create_import（inline 解析）+ run_commit 入库，返回批次 id。

    调用方已处于后台线程：inline_parse 同步解析避免占用第二个 worker 造成
    池内互等；commit 的 done/failed 事件由调用方按批次终态自行发布，
    此处只透传 progress（phase 改名 import，防止前端误判任务结束）。
    """
    content = csv_path.read_bytes()
    subject = str(plan.get("subject") or "综合")[:50]
    stamp = datetime.now().strftime("%m%d_%H%M")
    filename = f"AI生成-{subject}-{generated}题-{stamp}.csv"

    if publish:
        publish({"type": "progress", "phase": "import"})

    def import_publish(ev: dict) -> None:
        if publish and ev.get("type") == "progress":
            publish(
                {
                    "type": "progress",
                    "phase": "import",
                    "processed": ev.get("processed"),
                    "total": ev.get("total"),
                }
            )

    res = import_service.create_import(
        project_id, filename, content=content, inline_parse=True
    )
    batch_id = int(res["id"])
    batch = import_service.get_batch(batch_id)
    if batch["status"] != "preview":
        raise RuntimeError(batch.get("error") or f"解析失败（状态 {batch['status']}）")

    mapping = {"prompt": "question", "metadata": ["difficulty", "topic"]}
    if not import_service.try_begin_commit(batch_id):
        raise RuntimeError("批次正在入库中，请稍后手动确认导入")
    import_service.run_commit(
        batch_id, mapping, "skip", "record_and_continue",
        config.max_prompt_chars, import_publish,
    )
    final = import_service.get_batch(batch_id)
    if final["status"] != "committed":
        raise RuntimeError(final.get("error") or "入库失败")
    return batch_id
