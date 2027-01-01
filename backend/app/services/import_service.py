"""题集导入服务 — 设计书 §5：两阶段（preview → commit）、流式入库、回滚。

流程（§5.2）：
  创建批次(parsing) + 留存原始文件 → 后台流式解析生成预览 → 用户配置映射/策略
  → commit 后台流式入库（每 1000 行 flush，SSE 进度）→ 报告/错误明细 → 可回滚。

审查补充决策（docs/00-设计书审查.md §2.4）：
- commit 为异步任务（大文件不阻塞 API），响应 202 + SSE/轮询取最终报告；
  设计书 §6.4 的同步报告语义由 GET /api/imports/{id} 承载。
- 预览期「重复数」= 整行内容重复（此时尚未映射 prompt 列）；
  prompt 级去重在 commit 期按 dedup_policy 执行。
- 文件级去重：同项目 file_hash 相同（且批次未回滚/未失败）拒绝重复导入。
"""
from __future__ import annotations

import csv as csv_mod
import json
import logging
import shutil
import threading
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from sqlalchemy import delete as sa_delete
from sqlmodel import Session, select

from ..config import config
from ..domain.dedup import DEDUP_POLICIES, file_hash, file_hash_path, prompt_hash
from ..domain.mapper import Mapping, extract, validate_mapping
from ..domain.parsers import (
    ParseError,
    detect_columns,
    detect_encoding,
    detect_format,
    iter_rows,
)
from ..domain.validator import check_prompt
from ..infra.db import get_engine
from ..infra.tasks import runner
from ..models.tables import CollectionAttempt, ImportBatch, Project, PromptRecord, utcnow

logger = logging.getLogger("distill.import")

# 设计书 §5.5：解析生成器逐行 yield，每 1000 行 flush 一次事务
COMMIT_FLUSH_EVERY = 1000
ERROR_POLICIES = ("record_and_continue", "fail_fast")

PublishFn = Callable[[dict], None]

# 入库进行中标记（状态机无 committing 态，内存防重复提交；单进程内有效）。
# 审查第 2 轮 M1：check-then-add 存在 TOCTOU（API 检查与任务启动之间隔着
# 线程池排队，窗口可达秒级）→ 改为带锁的原子 try_begin_commit，API 在
# submit 之前占位，任务结束时释放。
_active_commits: set[int] = set()
_commits_lock = threading.Lock()


def is_commit_active(batch_id: int) -> bool:
    return batch_id in _active_commits


def try_begin_commit(batch_id: int) -> bool:
    """原子占位：已有入库任务则返回 False（调用方应 409）。"""
    with _commits_lock:
        if batch_id in _active_commits:
            return False
        _active_commits.add(batch_id)
        return True


def end_commit(batch_id: int) -> None:
    with _commits_lock:
        _active_commits.discard(batch_id)


class ImportServiceError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# ── 文件留存与 sidecar ──


def _safe_filename(name: str) -> str:
    """文件名白名单化（设计书 §10 路径穿越防护）：仅保留安全字符。"""
    base = Path(str(name).replace("\\", "/")).name
    cleaned = "".join(
        c if (c.isalnum() or c in "._- ") else "_" for c in base
    ).strip()
    cleaned = cleaned.replace(" ", "_")[:120]
    return cleaned or "upload"


def _batch_dir(project_id: int) -> Path:
    d = config.uploads_dir / str(project_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _preview_path(batch: ImportBatch) -> Path:
    return _batch_dir(batch.project_id) / f"preview_b{batch.id}.json"


def _error_report_path(batch: ImportBatch) -> Path:
    return _batch_dir(batch.project_id) / f"errors_b{batch.id}.csv"


def _read_preview(batch: ImportBatch) -> dict | None:
    p = _preview_path(batch)
    try:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("预览文件损坏: %s", p)
    return None


def _write_preview(batch: ImportBatch, data: dict) -> None:
    _preview_path(batch).write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )


def _batch_error(batch: ImportBatch) -> str | None:
    """failed 批次的原因（存于预览 sidecar，避免破坏 §4.2 表结构）。"""
    preview = _read_preview(batch)
    if preview and preview.get("error"):
        return str(preview["error"])
    return None


def _iso(dt: datetime) -> str:
    return dt.astimezone().isoformat() if dt.tzinfo else f"{dt.isoformat()}Z"


def batch_dict(b: ImportBatch) -> dict:
    return {
        "id": b.id,
        "project_id": b.project_id,
        "source_filename": b.source_filename,
        "source_format": b.source_format,
        "file_hash": b.file_hash,
        "encoding": b.encoding,
        "total_rows": b.total_rows,
        "success_rows": b.success_rows,
        "skipped_rows": b.skipped_rows,
        "failed_rows": b.failed_rows,
        "status": b.status,
        "error": _batch_error(b) if b.status == "failed" else None,
        "has_error_report": bool(
            b.error_report_path and Path(b.error_report_path).exists()
        ),
        "created_at": _iso(b.created_at),
    }


# ── 创建导入（阶段一）──


def create_import(
    project_id: int,
    filename: str,
    content: bytes | None = None,
    source_path: str | None = None,
    inline_parse: bool = False,
) -> dict:
    """创建导入批次并启动后台解析。content（web 上传）与 source_path（Tauri
    本地文件引用）二选一。

    inline_parse=True：同步解析（不走线程池）——供 AI 出题自动入库等
    「调用方已在后台线程」的场景，避免占用第二个 worker 与自身互等。
    """
    limit = config.max_file_mb * 1024 * 1024
    with Session(get_engine()) as session:
        project = session.get(Project, project_id)
        if project is None:
            raise ImportServiceError(404, "项目不存在")

        if source_path:
            src = Path(source_path)
            if not src.is_file():
                raise ImportServiceError(422, f"文件不存在: {source_path}")
            try:
                size = src.stat().st_size
            except OSError as e:
                raise ImportServiceError(422, f"文件不可读: {e}") from e
            filename = filename or src.name
        else:
            if content is None:
                raise ImportServiceError(422, "缺少文件内容")
            size = len(content)
            src = None

        if size > limit:
            raise ImportServiceError(
                413, f"文件超过上限 {config.max_file_mb}MB（设计书 §1.3）"
            )
        if size == 0:
            raise ImportServiceError(422, "文件为空")

        fmt = detect_format(filename)
        if not fmt:
            raise ImportServiceError(
                422, "不支持的文件格式（仅 csv / txt / jsonl / json）"
            )

        fh = file_hash(content) if content is not None else file_hash_path(src)  # type: ignore[arg-type]
        # 文件级去重（设计书 §4.3）：parsing/preview/committed 拦截重复导入；
        # rolled_back（已撤销）与 failed（导入未成功，审查第 2 轮 M5 恢复路径）
        # 放行，允许用户重新导入同一文件。
        existing = session.exec(
            select(ImportBatch).where(
                ImportBatch.project_id == project_id,
                ImportBatch.file_hash == fh,
                ImportBatch.status.notin_(["rolled_back", "failed"]),  # type: ignore[attr-defined]
            )
        ).first()
        if existing is not None:
            raise ImportServiceError(
                409, f"相同内容的文件已导入（批次 #{existing.id}），未重复入库"
            )

        batch = ImportBatch(
            project_id=project_id,
            source_filename=Path(filename).name,
            source_format=fmt,
            file_hash=fh,
            stored_path="",  # 落盘后回填
            status="parsing",
        )
        session.add(batch)
        session.commit()
        session.refresh(batch)

        # 留存原始文件（设计书 §5.2 ③：可追溯、可复现）
        dest = _batch_dir(project_id) / f"b{batch.id}_{uuid.uuid4().hex[:8]}_{_safe_filename(filename)}"
        try:
            if src is not None:
                with open(src, "rb") as fi, open(dest, "wb") as fo:
                    shutil.copyfileobj(fi, fo, 1024 * 1024)
            else:
                dest.write_bytes(content)  # type: ignore[arg-type]
        except OSError as e:
            # 先写错误 sidecar 再翻状态（同 _fail_batch：避免 failed 可见但 error 不可读）
            try:
                _write_preview(batch, {"error": f"文件留存失败: {e}"})
            except OSError:
                pass
            batch.status = "failed"
            session.add(batch)
            session.commit()
            raise ImportServiceError(500, f"文件留存失败: {e}") from e
        batch.stored_path = str(dest)
        session.add(batch)
        session.commit()
        result = batch_dict(batch)  # 会话内取值（commit 后属性过期，会话关闭即失效）
        batch_id = batch.id or 0

    if inline_parse:
        parse_preview(batch_id, lambda _ev: None)
    else:
        runner.submit(parse_preview, batch_id, channel=f"import:{batch_id}")
    return result


# ── 解析预览（后台任务）──


def _row_key(row_data: dict | str | None) -> str:
    if isinstance(row_data, dict):
        return json.dumps(row_data, sort_keys=True, ensure_ascii=False, default=str)
    return str(row_data)


def _fail_batch(session: Session, batch: ImportBatch, message: str) -> None:
    # 先写错误 sidecar、再翻状态：消除「failed 已可见但 error 尚不可读」
    # 的竞态窗口（轮询方会在同一帧读到 status=failed + error=None）。
    try:
        _write_preview(batch, {"error": message})
    except OSError:
        pass
    batch.status = "failed"
    session.add(batch)
    session.commit()


def parse_preview(batch_id: int, publish: PublishFn) -> None:
    """阶段一：流式解析 → 编码检测 → 列/样例/统计 → status=preview。"""
    with Session(get_engine()) as session:
        batch = session.get(ImportBatch, batch_id)
        if batch is None:
            return
        path = Path(batch.stored_path or "")
        if not path.is_file():
            _fail_batch(session, batch, "留存文件丢失，无法解析")
            publish({"type": "failed", "message": "留存文件丢失"})
            return

        encoding = detect_encoding(path)
        batch.encoding = encoding
        columns = detect_columns(path, batch.source_format, encoding)

        samples: list[dict] = []
        total = empty = bad = dup = 0
        seen: set[str] = set()
        max_rows = config.max_rows
        try:
            for row in iter_rows(path, batch.source_format, encoding):
                total += 1
                if total > max_rows:
                    _fail_batch(
                        session,
                        batch,
                        f"行数超过上限 {max_rows:,}（设计书 §1.3，可配置 DISTILL_MAX_ROWS）",
                    )
                    publish({"type": "failed", "message": "行数超过上限"})
                    return
                if row.is_empty:
                    empty += 1
                    continue
                if row.error:
                    bad += 1
                    continue
                key = _row_key(row.data)
                if key in seen:
                    dup += 1
                else:
                    seen.add(key)
                if len(samples) < config.preview_rows:
                    samples.append({"row": row.row_number, "data": row.data})
                if total % 2000 == 0:
                    publish(
                        {"type": "progress", "phase": "parse", "processed": total}
                    )
        except (ParseError, OSError) as e:
            _fail_batch(session, batch, f"解析失败: {e}")
            publish({"type": "failed", "message": f"解析失败: {e}"})
            return

        preview = {
            "format": batch.source_format,
            "encoding": encoding,
            "columns": columns,
            "samples": samples,
            "total_rows": total,
            "empty_rows": empty,
            "bad_rows": bad,
            "dup_rows": dup,  # 整行内容重复（映射前口径）
            "file_size": path.stat().st_size,
        }
        _write_preview(batch, preview)
        batch.total_rows = total
        batch.status = "preview"
        session.add(batch)
        session.commit()
        publish(
            {
                "type": "done",
                "phase": "parse",
                "status": "preview",
                "total_rows": total,
                "empty_rows": empty,
                "bad_rows": bad,
                "dup_rows": dup,
            }
        )
        logger.info(
            "导入预览完成 batch=%s rows=%s empty=%s bad=%s dup=%s",
            batch_id, total, empty, bad, dup,
        )


# ── 确认导入（阶段二）──


def _apply_dedup(
    session: Session,
    existing: PromptRecord,
    prompt: str,
    system_prompt: str | None,
    meta: dict,
    policy: str,
) -> str:
    """返回 "success"（覆盖入库）或 "skipped"（跳过/标记）。"""
    if policy == "skip":
        return "skipped"
    if policy == "overwrite":
        if existing.teacher_response:
            # 已有收集响应：覆盖 prompt 会使响应失配 → 降级为标记
            _bump_dup_count(session, existing)
            return "skipped"
        existing.system_prompt = system_prompt
        existing.metadata_json = json.dumps(meta, ensure_ascii=False)
        if existing.status == "failed":
            existing.status = "pending"
            existing.error_message = None
        existing.updated_at = utcnow()
        session.add(existing)
        return "success"
    # mark：保留并标记（设计书 §4.3）
    _bump_dup_count(session, existing)
    return "skipped"


def _bump_dup_count(session: Session, rec: PromptRecord) -> None:
    try:
        meta = json.loads(rec.metadata_json or "{}")
    except json.JSONDecodeError:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    try:
        meta["_dup_count"] = int(meta.get("_dup_count", 0)) + 1
    except (TypeError, ValueError):
        meta["_dup_count"] = 1
    rec.metadata_json = json.dumps(meta, ensure_ascii=False)
    rec.updated_at = utcnow()
    session.add(rec)


def _delete_batch_records(session: Session, batch_id: int) -> int:
    ids = session.exec(
        select(PromptRecord.id).where(PromptRecord.batch_id == batch_id)
    ).all()
    for rid in ids:
        session.exec(
            sa_delete(CollectionAttempt).where(CollectionAttempt.prompt_id == rid)
        )
        session.exec(sa_delete(PromptRecord).where(PromptRecord.id == rid))
    return len(ids)


def _write_error_report(batch: ImportBatch, errors: list[tuple[int, str, str]]) -> None:
    """失败行写 error_report.csv：row_number, reason, raw_line（设计书 §5.6）。"""
    path = _error_report_path(batch)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv_mod.writer(f)
        w.writerow(["row_number", "reason", "raw_line"])
        for row_number, reason, raw in errors:
            w.writerow([row_number, reason, raw[:2000]])
    batch.error_report_path = str(path)


def run_commit(
    batch_id: int,
    mapping_raw: dict,
    dedup_policy: str,
    error_policy: str,
    max_prompt_chars: int,
    publish: PublishFn,
) -> None:
    """阶段二：流式入库（后台任务）。映射校验失败/中断 → status=failed。

    防重占位由 API 层在 submit 前 try_begin_commit 完成（审查第 2 轮 M1：
    消除「API 检查 → 任务启动」之间的 TOCTOU）；本函数只负责确保释放。
    """
    try:
        _run_commit_inner(
            batch_id, mapping_raw, dedup_policy, error_policy, max_prompt_chars, publish
        )
    finally:
        end_commit(batch_id)


def _run_commit_inner(
    batch_id: int,
    mapping_raw: dict,
    dedup_policy: str,
    error_policy: str,
    max_prompt_chars: int,
    publish: PublishFn,
) -> None:
    with Session(get_engine()) as session:
        batch = session.get(ImportBatch, batch_id)
        if batch is None or batch.status != "preview":
            return
        preview = _read_preview(batch) or {}
        columns = preview.get("columns") or []
        mapping, errs = validate_mapping(mapping_raw, columns, batch.source_format)
        if errs:
            _fail_batch(session, batch, "映射校验失败：" + "；".join(errs))
            publish({"type": "failed", "message": "；".join(errs)})
            return

        # 映射配置随批次持久化（设计书 §5.3：便于复现）
        batch.mapping_json = json.dumps(
            {
                "request": mapping_raw,
                "resolved": {
                    "prompt": mapping.prompt,
                    "system_prompt": mapping.system_prompt,
                    "metadata": mapping.metadata,
                    "include_unmapped": mapping.include_unmapped,
                },
                "dedup_policy": dedup_policy,
                "error_policy": error_policy,
                "max_prompt_chars": max_prompt_chars,
            },
            ensure_ascii=False,
        )
        session.add(batch)
        session.commit()

        path = Path(batch.stored_path or "")
        if not path.is_file():
            _fail_batch(session, batch, "留存文件丢失，无法入库")
            publish({"type": "failed", "message": "留存文件丢失"})
            return

        success = skipped = failed = 0
        errors: list[tuple[int, str, str]] = []
        buffer: list[PromptRecord] = []
        # 项目内既有 hash → 记录 id（含本批已插入项，支持批内去重）
        hash_map: dict[str, int] = {
            h: rid
            for h, rid in session.exec(
                select(PromptRecord.prompt_hash, PromptRecord.id).where(
                    PromptRecord.project_id == batch.project_id
                )
            ).all()
        }
        total = int(preview.get("total_rows") or 0)
        processed = 0
        aborted = False

        try:
            for row in iter_rows(path, batch.source_format, batch.encoding or "utf-8"):
                processed += 1
                if processed % 500 == 0:
                    publish(
                        {
                            "type": "progress",
                            "phase": "commit",
                            "processed": processed,
                            "total": total,
                        }
                    )
                if row.is_empty:
                    skipped += 1
                    continue
                if row.error:
                    errors.append((row.row_number, row.error, row.raw))
                    if error_policy == "fail_fast":
                        aborted = True
                        break
                    failed += 1
                    continue
                prompt, sysp, meta, err = extract(row, mapping)
                if err:
                    errors.append((row.row_number, err, row.raw))
                    if error_policy == "fail_fast":
                        aborted = True
                        break
                    failed += 1
                    continue
                chk = check_prompt(prompt, max_prompt_chars)
                if chk.skip:
                    skipped += 1
                    continue
                if chk.fail:
                    errors.append((row.row_number, chk.fail, row.raw))
                    if error_policy == "fail_fast":
                        aborted = True
                        break
                    failed += 1
                    continue

                h = prompt_hash(prompt)
                existing_id = hash_map.get(h)
                if existing_id is not None:
                    existing = session.get(PromptRecord, existing_id)
                    if existing is None:
                        skipped += 1
                        continue
                    action = _apply_dedup(
                        session, existing, prompt, sysp, meta, dedup_policy
                    )
                    if action == "success":
                        success += 1
                    else:
                        skipped += 1
                    continue

                buffer.append(
                    PromptRecord(
                        project_id=batch.project_id,
                        batch_id=batch.id,
                        prompt_text=prompt,
                        prompt_hash=h,
                        system_prompt=sysp,
                        metadata_json=json.dumps(meta, ensure_ascii=False),
                        source_row=row.row_number,
                        source_file=batch.source_filename,
                        status="pending",
                    )
                )
                success += 1
                if len(buffer) >= COMMIT_FLUSH_EVERY:
                    session.add_all(buffer)
                    session.flush()  # 取得自增 id
                    for r in buffer:
                        hash_map[r.prompt_hash] = r.id or 0
                    buffer = []
                    session.commit()  # 设计书 §5.5：每 1000 行 flush 事务
        except (ParseError, OSError) as e:
            # 非预期中断：已提交部分保留（可回滚），批次置 failed
            session.rollback()
            _fail_batch(session, batch, f"入库中断: {e}")
            publish({"type": "failed", "message": f"入库中断: {e}"})
            return
        except Exception as e:  # noqa: BLE001
            # 审查第 2 轮 M1 补强：UNIQUE 冲突等意外异常不得让批次滞留
            # preview / 任务无声死亡（runner 只会发「内部错误」SSE）。
            logger.exception("入库意外异常 batch=%s", batch_id)
            session.rollback()
            _fail_batch(session, batch, f"入库失败: {e}")
            publish({"type": "failed", "message": f"入库失败: {e}"})
            return

        if buffer:
            session.add_all(buffer)
            session.flush()
            for r in buffer:
                hash_map[r.prompt_hash] = r.id or 0
            buffer = []
            session.commit()

        if aborted:
            # fail_fast：整批回滚（删除本批全部入库记录），不留半批数据
            n = _delete_batch_records(session, batch_id)
            batch.status = "failed"
            batch.success_rows = 0
            batch.skipped_rows = skipped
            batch.failed_rows = len(errors)
            session.add(batch)
            session.commit()
            _write_error_report(batch, errors)
            session.add(batch)
            session.commit()
            publish(
                {
                    "type": "failed",
                    "message": f"fail_fast 中止：{len(errors)} 个错误行，已回滚 {n} 条入库记录",
                }
            )
            return

        if errors:
            _write_error_report(batch, errors)
        batch.total_rows = max(total, processed)
        batch.success_rows = success
        batch.skipped_rows = skipped
        batch.failed_rows = failed
        batch.status = "committed"
        session.add(batch)
        session.commit()
        publish(
            {
                "type": "done",
                "phase": "commit",
                "status": "committed",
                "success": success,
                "skipped": skipped,
                "failed": failed,
            }
        )
        logger.info(
            "导入入库完成 batch=%s success=%s skipped=%s failed=%s",
            batch_id, success, skipped, failed,
        )


# ── 回滚（设计书 §5.6）──


def rollback_import(batch_id: int, force: bool = False) -> dict:
    """默认仅删除 pending 记录；force=True 连同已完成/失败记录一并删除。"""
    with Session(get_engine()) as session:
        batch = session.get(ImportBatch, batch_id)
        if batch is None:
            raise ImportServiceError(404, "批次不存在")
        if batch.status == "rolled_back":
            raise ImportServiceError(409, "批次已回滚")
        if batch.status not in ("committed", "failed", "preview"):
            # parsing/committing 进行中不可回滚（避免与后台任务竞争）
            raise ImportServiceError(409, f"当前状态 {batch.status} 不可回滚")
        # 审查第 2 轮 M2：commit 进行期间状态仍为 preview，必须额外拦截，
        # 否则「回滚删除记录 → commit 任务继续插入并覆写 committed」
        # 会产生已回滚批次却含孤儿记录的不一致。
        if is_commit_active(batch_id):
            raise ImportServiceError(409, "批次正在入库中，请稍后再回滚")

        stmt = select(PromptRecord).where(PromptRecord.batch_id == batch_id)
        if not force:
            stmt = stmt.where(PromptRecord.status == "pending")
        records = session.exec(stmt).all()
        for r in records:
            session.exec(
                sa_delete(CollectionAttempt).where(
                    CollectionAttempt.prompt_id == r.id
                )
            )
            session.delete(r)
        deleted = len(records)
        batch.status = "rolled_back"
        session.add(batch)
        session.commit()
        logger.info("批次回滚 batch=%s deleted=%s force=%s", batch_id, deleted, force)
        return {"ok": True, "batch_id": batch_id, "deleted_records": deleted}


# ── 启动恢复（审查第 2 轮 M5）──


def recover_interrupted_batches() -> int:
    """进程中断（如桌面模式退出走 os._exit）会把批次遗留在 parsing 态：
    不可 commit（须 preview）、不可回滚、同文件再导入被文件级去重 409 拦截，
    形成死状态。启动时统一置 failed 并写原因 sidecar，恢复可导入性。"""
    with Session(get_engine()) as session:
        batches = session.exec(
            select(ImportBatch).where(ImportBatch.status == "parsing")
        ).all()
        for b in batches:
            _fail_batch(
                session, b, "上次运行中断（解析未完成），请重新导入该文件"
            )
        return len(batches)


# ── 查询辅助 ──


def list_imports(project_id: int) -> list[dict]:
    with Session(get_engine()) as session:
        if session.get(Project, project_id) is None:
            raise ImportServiceError(404, "项目不存在")
        batches = session.exec(
            select(ImportBatch)
            .where(ImportBatch.project_id == project_id)
            .order_by(ImportBatch.created_at.desc())
        ).all()
        return [batch_dict(b) for b in batches]


def get_batch(batch_id: int) -> dict:
    with Session(get_engine()) as session:
        batch = session.get(ImportBatch, batch_id)
        if batch is None:
            raise ImportServiceError(404, "批次不存在")
        return batch_dict(batch)


def get_preview(batch_id: int) -> dict:
    with Session(get_engine()) as session:
        batch = session.get(ImportBatch, batch_id)
        if batch is None:
            raise ImportServiceError(404, "批次不存在")
        preview = _read_preview(batch)
        if preview is None:
            raise ImportServiceError(
                409, f"预览尚未生成（当前状态 {batch.status}），请稍后刷新"
            )
        return {**preview, "batch_id": batch_id, "status": batch.status}


def get_error_report_path(batch_id: int) -> Path:
    with Session(get_engine()) as session:
        batch = session.get(ImportBatch, batch_id)
        if batch is None:
            raise ImportServiceError(404, "批次不存在")
        if not batch.error_report_path or not Path(batch.error_report_path).exists():
            raise ImportServiceError(404, "无错误报告（该批次无失败行或已清理）")
        return Path(batch.error_report_path)


# 供 API 层使用的映射校验（同步预检，避免无效任务入队）
def prepare_commit_check(
    batch: ImportBatch, mapping_raw: dict, dedup_policy: str, error_policy: str
) -> Mapping:
    if batch.status != "preview":
        raise ImportServiceError(
            409, f"当前状态 {batch.status} 不可确认导入（须为 preview）"
        )
    if dedup_policy not in DEDUP_POLICIES:
        raise ImportServiceError(422, f"dedup_policy 须为 {'/'.join(DEDUP_POLICIES)}")
    if error_policy not in ERROR_POLICIES:
        raise ImportServiceError(
            422, f"error_policy 须为 {'/'.join(ERROR_POLICIES)}"
        )
    preview = _read_preview(batch) or {}
    columns = preview.get("columns") or []
    mapping, errs = validate_mapping(mapping_raw, columns, batch.source_format)
    if errs:
        raise ImportServiceError(422, "映射校验失败：" + "；".join(errs))
    return mapping