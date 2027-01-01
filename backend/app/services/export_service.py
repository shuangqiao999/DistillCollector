"""导出服务 — 设计书 §9：质量门禁 → messages JSONL → manifest.json。

门禁顺序（§9.4）：
  completed + teacher_response 非空
  → 长度/编码/格式校验（控制字符清理、空白响应剔除、最小响应长度）
  → PII/敏感信息过滤（off/mask/drop，统计入 manifest）
  → 项目内去重 + 响应近似去重（归一化 sha256 精确去重，审查报告 §2 决策）
  → 人工抽检标记（驳回记录默认剔除）
  → train/val/test 划分（固定 seed 可复现）
  → 生成 manifest.json → 输出 distillation_dataset.jsonl

输出行格式与主流 SFT 管线（LLaMA-Factory 等）兼容：
  {"messages": [{"role": "system", ...}, {"role": "user", ...}, {"role": "assistant", ...}]}
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
from dataclasses import dataclass, field
from pathlib import Path

from sqlmodel import Session, select

from .. import __version__
from ..config import config
from ..domain.dedup import near_dup_hash
from ..domain.pii import PII_POLICIES, scan_and_filter
from ..infra.db import get_engine
from ..infra.tasks import runner
from ..models.tables import ExportJob, ImportBatch, Project, PromptRecord, utcnow

logger = logging.getLogger("distill.export")

REVIEW_KEY = "_review"  # PromptRecord.metadata_json 内的人工抽检键（审查报告 §1 决策）

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class ExportServiceError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass
class ExportFilters:
    min_response_chars: int = 0
    tag: str = ""  # "key=value"（metadata 启发式筛选）
    include_unreviewed: bool = True  # False = 仅导出已抽检通过
    exclude_rejected: bool = True  # 抽检驳回的记录剔除
    dedup_responses: bool = True  # 响应近似去重
    pii_policy: str = "mask"  # off / mask / drop
    val_ratio: float = 0.0
    test_ratio: float = 0.0
    seed: int = 42

    def split_enabled(self) -> bool:
        return self.val_ratio > 0 or self.test_ratio > 0


@dataclass
class ExportRow:
    record_id: int
    batch_id: int | None
    prompt_text: str
    system_prompt: str | None
    teacher_response: str
    split: str = "train"


@dataclass
class GateStats:
    eligible: int = 0  # completed + 非空
    format_dropped: int = 0
    too_short: int = 0
    rejected_excluded: int = 0
    unreviewed_excluded: int = 0
    tag_dropped: int = 0
    pii_hits: dict[str, int] = field(default_factory=dict)
    pii_dropped: int = 0
    dedup_removed: int = 0
    review_counts: dict[str, int] = field(
        default_factory=lambda: {"approved": 0, "rejected": 0, "unreviewed": 0}
    )
    final: int = 0

    def as_dict(self) -> dict:
        return {
            "eligible": self.eligible,
            "format_dropped": self.format_dropped,
            "too_short": self.too_short,
            "rejected_excluded": self.rejected_excluded,
            "unreviewed_excluded": self.unreviewed_excluded,
            "tag_dropped": self.tag_dropped,
            "pii": {"policy_hits": self.pii_hits, "dropped": self.pii_dropped},
            "dedup_removed": self.dedup_removed,
            "review": self.review_counts,
            "final": self.final,
        }


def get_review(rec: PromptRecord) -> dict | None:
    try:
        meta = json.loads(rec.metadata_json or "{}")
    except json.JSONDecodeError:
        return None
    rv = meta.get(REVIEW_KEY) if isinstance(meta, dict) else None
    return rv if isinstance(rv, dict) else None


def _like_pattern(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# ── 门禁管线 ──


def run_gates(
    project_id: int, filters: ExportFilters, publish=None
) -> tuple[list[ExportRow], GateStats]:
    """执行全部门禁，返回通过记录与统计（不写文件；preview 与导出共用）。"""
    if filters.pii_policy not in PII_POLICIES:
        raise ExportServiceError(422, f"pii_policy 须为 {'/'.join(PII_POLICIES)}")
    if not (0 <= filters.val_ratio < 1) or not (0 <= filters.test_ratio < 1):
        raise ExportServiceError(422, "val_ratio / test_ratio 须在 [0,1)")
    if filters.val_ratio + filters.test_ratio >= 1:
        raise ExportServiceError(422, "val_ratio + test_ratio 必须小于 1")
    if filters.min_response_chars < 0:
        raise ExportServiceError(422, "min_response_chars 不能为负")

    # 预解析标签筛选（避免循环内重复解析）
    tag_key: str | None = None
    tag_value = ""
    if filters.tag:
        if "=" not in filters.tag:
            raise ExportServiceError(422, "tag 须为 key=value 形式")
        tag_key, _, tag_value = filters.tag.partition("=")
        tag_key = tag_key.strip()
        tag_value = tag_value.strip()

    stats = GateStats()
    rows: list[ExportRow] = []
    with Session(get_engine()) as session:
        project = session.get(Project, project_id)
        if project is None:
            raise ExportServiceError(404, "项目不存在")

        recs = session.exec(
            select(PromptRecord)
            .where(
                PromptRecord.project_id == project_id,
                PromptRecord.status == "completed",
            )
            .order_by(PromptRecord.id)  # type: ignore[attr-defined]
        ).all()
        stats.eligible = len(recs)

        for rec in recs:
            # 门禁 1：teacher_response 非空
            resp = (rec.teacher_response or "").strip()
            if not resp:
                continue

            # 门禁 2：格式校验（控制字符清理；清理后为空 → 剔除）
            resp = _CONTROL_RE.sub("", resp)
            if not resp.strip():
                stats.format_dropped += 1
                continue

            # 门禁 3：最小响应长度
            if len(resp) < filters.min_response_chars:
                stats.too_short += 1
                continue

            # 门禁 4：人工抽检标记
            rv = get_review(rec)
            if rv is None:
                stats.review_counts["unreviewed"] += 1
                if not filters.include_unreviewed:
                    stats.unreviewed_excluded += 1
                    continue
            elif rv.get("approved") is True:
                stats.review_counts["approved"] += 1
            else:
                stats.review_counts["rejected"] += 1
                if filters.exclude_rejected:
                    stats.rejected_excluded += 1
                    continue

            # 门禁 5：metadata 标签筛选（"key=value" 精确匹配）
            if tag_key is not None:
                try:
                    meta = json.loads(rec.metadata_json or "{}")
                    matched = isinstance(meta, dict) and str(
                        meta.get(tag_key, "")
                    ) == tag_value
                except json.JSONDecodeError:
                    matched = False
                if not matched:
                    stats.tag_dropped += 1
                    continue

            # 门禁 6：PII 过滤 — 数据集内全部文本（prompt/system/响应）都脱敏，
            # 防止敏感信息经 prompt 字段泄露（设计书 §10 隐私数据）。
            masked: dict[str, str | None] = {
                "prompt": rec.prompt_text,
                "system": rec.system_prompt,
                "response": resp,
            }
            pii_drop = False
            for name, value in list(masked.items()):
                if not value:
                    continue
                res = scan_and_filter(value, filters.pii_policy)
                for k, n in res.hits.items():
                    stats.pii_hits[k] = stats.pii_hits.get(k, 0) + n
                if res.text is None:
                    pii_drop = True
                    break
                masked[name] = res.text
            if pii_drop:
                stats.pii_dropped += 1
                continue

            rows.append(
                ExportRow(
                    record_id=rec.id or 0,
                    batch_id=rec.batch_id,
                    prompt_text=masked["prompt"] or rec.prompt_text,
                    system_prompt=masked["system"],
                    teacher_response=masked["response"] or resp,
                )
            )

        # 门禁 7：响应近似去重（归一化 sha256；保留首条）
        if filters.dedup_responses:
            seen: set[str] = set()
            deduped: list[ExportRow] = []
            for r in rows:
                h = near_dup_hash(r.teacher_response)
                if h in seen:
                    stats.dedup_removed += 1
                    continue
                seen.add(h)
                deduped.append(r)
            rows = deduped

    stats.final = len(rows)
    if publish:
        publish({"type": "progress", "phase": "gates", **stats.as_dict()})
    return rows, stats


def apply_split(rows: list[ExportRow], filters: ExportFilters) -> dict[str, int]:
    """train/val/test 划分（固定 seed 可复现，审查报告 §2 决策）。"""
    if not filters.split_enabled():
        return {"train": len(rows)}
    rng = random.Random(filters.seed)
    order = list(range(len(rows)))
    rng.shuffle(order)
    n = len(rows)
    n_test = int(n * filters.test_ratio)
    n_val = int(n * filters.val_ratio)
    n_train = n - n_test - n_val
    for i, idx in enumerate(order):
        if i < n_train:
            rows[idx].split = "train"
        elif i < n_train + n_val:
            rows[idx].split = "val"
        else:
            rows[idx].split = "test"
    return {"train": n_train, "val": n_val, "test": n_test}


# ── 文件输出 ──


def _messages_of(r: ExportRow) -> dict:
    messages: list[dict] = []
    if r.system_prompt:
        messages.append({"role": "system", "content": r.system_prompt})
    messages.append({"role": "user", "content": r.prompt_text})
    messages.append({"role": "assistant", "content": r.teacher_response})
    return {"messages": messages}


def _write_jsonl(path: Path, rows: list[ExportRow]) -> str:
    """写 JSONL（流式逐行），返回 sha256。"""
    h = hashlib.sha256()
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            line = json.dumps(_messages_of(r), ensure_ascii=False) + "\n"
            f.write(line)
            h.update(line.encode("utf-8"))
    return h.hexdigest()


def _export_dir(project_id: int, job_id: int) -> Path:
    d = config.exports_dir / str(project_id) / f"export_{job_id}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def job_dict(j: ExportJob) -> dict:
    files: list[str] = []
    if j.output_path:
        d = Path(j.output_path)
        if d.is_dir():
            files = sorted(p.name for p in d.iterdir() if p.is_file())
    try:
        filters = json.loads(j.filter_json or "{}")
    except json.JSONDecodeError:
        filters = {}
    return {
        "id": j.id,
        "project_id": j.project_id,
        "status": j.status,
        "row_count": j.row_count,
        "output_dir": j.output_path,
        "manifest_path": j.manifest_path,
        "files": files,
        "filters": filters,
        "error": _job_error(j),
        "created_at": j.created_at.isoformat() if j.created_at else None,
    }


def _job_error(j: ExportJob) -> str | None:
    """failed 原因存于 manifest sidecar（避免改表结构）。"""
    if j.status != "failed" or not j.manifest_path:
        return None
    try:
        data = json.loads(Path(j.manifest_path).read_text(encoding="utf-8"))
        return data.get("error")
    except (OSError, json.JSONDecodeError):
        return None


# ── 创建与执行 ──


def create_export(project_id: int, filters: ExportFilters) -> dict:
    with Session(get_engine()) as session:
        project = session.get(Project, project_id)
        if project is None:
            raise ExportServiceError(404, "项目不存在")
        # 预检（快速失败，避免空任务）
        rows, _ = run_gates(project_id, filters)
        if not rows:
            raise ExportServiceError(
                409, "没有符合导出条件的记录（需 completed 且响应非空并通过门禁）"
            )
        job = ExportJob(
            project_id=project_id,
            output_path="",
            filter_json=json.dumps(filters.__dict__, ensure_ascii=False),
            status="running",
        )
        session.add(job)
        session.commit()
        session.refresh(job)
        job_id = job.id or 0

    runner.submit(
        run_export, job_id, project_id, filters, channel=f"export:{job_id}"
    )
    return job_dict(job)


def run_export(
    job_id: int, project_id: int, filters: ExportFilters, publish
) -> None:
    """后台导出任务（线程池）：门禁 → 划分 → 写文件 → manifest。"""
    session = Session(get_engine())
    out_dir: Path | None = None
    try:
        job = session.get(ExportJob, job_id)
        project = session.get(Project, project_id)
        if job is None or project is None:
            return
        # 审查第 2 轮 M6：目录构建纳入保护（mkdir 失败也走 _fail，
        # 不让 job 永久停留 running）
        out_dir = _export_dir(project_id, job_id)
        teacher_model = project.teacher_model
        teacher_endpoint = project.teacher_endpoint
        project_name = project.name

        def _fail(message: str) -> None:
            # 先写 manifest sidecar、再翻状态（同导入 _fail_batch：避免
            # failed 可见但 error 尚不可读的竞态窗口）
            try:
                (out_dir / "manifest.json").write_text(
                    json.dumps(
                        {"error": message, "project_id": project_id, "job_id": job_id},
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                manifest_rel = str(out_dir / "manifest.json")
            except OSError:
                manifest_rel = None
            job.status = "failed"
            if manifest_rel:
                job.manifest_path = manifest_rel
            session.add(job)
            session.commit()
            publish({"type": "failed", "message": message})

        try:
            rows, stats = run_gates(project_id, filters, publish=publish)
            if not rows:
                _fail("门禁后没有可导出的记录")
                return

            split_counts = apply_split(rows, filters)
            publish(
                {
                    "type": "progress",
                    "phase": "split",
                    "rows": len(rows),
                    "split": split_counts,
                }
            )

            # 写数据集文件
            file_entries: list[dict] = []
            main_name = "distillation_dataset.jsonl"
            if filters.split_enabled():
                for split_name in ("train", "val", "test"):
                    part = [r for r in rows if r.split == split_name]
                    if not part:
                        continue
                    fname = f"distillation_dataset.{split_name}.jsonl"
                    digest = _write_jsonl(out_dir / fname, part)
                    file_entries.append(
                        {"name": fname, "rows": len(part), "sha256": digest}
                    )
            else:
                digest = _write_jsonl(out_dir / main_name, rows)
                file_entries.append(
                    {"name": main_name, "rows": len(rows), "sha256": digest}
                )

            # 批次溯源（manifest.batches）
            batch_ids = sorted({r.batch_id for r in rows if r.batch_id})
            batches_info: list[dict] = []
            if batch_ids:
                for b in session.exec(
                    select(ImportBatch).where(ImportBatch.id.in_(batch_ids))  # type: ignore[attr-defined]
                ).all():
                    batches_info.append(
                        {
                            "batch_id": b.id,
                            "source_filename": b.source_filename,
                            "records": sum(
                                1 for r in rows if r.batch_id == b.id
                            ),
                        }
                    )

            manifest = {
                "app": "distill-collector",
                "version": __version__,
                "project_id": project_id,
                "project_name": project_name,
                "teacher_model": teacher_model,
                "teacher_endpoint": teacher_endpoint,
                "created_at": utcnow().isoformat(),
                "filters": filters.__dict__,
                "gates": stats.as_dict(),
                "split": {
                    "enabled": filters.split_enabled(),
                    "val_ratio": filters.val_ratio,
                    "test_ratio": filters.test_ratio,
                    "seed": filters.seed,
                    "counts": split_counts,
                },
                "batches": batches_info,
                "files": file_entries,
                "total_rows": len(rows),
                # 审查第 2 轮 L7：split 模式下原值只是第一个分片（train）的
                # 哈希，字段名却暗示整个数据集 → 改为对全部分片哈希的聚合值
                # （分片顺序固定，可复现）；单文件模式保持原语义。
                "dataset_sha256": (
                    hashlib.sha256(
                        "".join(f["sha256"] for f in file_entries).encode("utf-8")
                    ).hexdigest()
                    if file_entries and filters.split_enabled()
                    else (file_entries[0]["sha256"] if file_entries else None)
                ),
            }
            manifest_path = out_dir / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )

            job.status = "completed"
            job.row_count = len(rows)
            job.output_path = str(out_dir)
            job.manifest_path = str(manifest_path)
            session.add(job)
            session.commit()
            publish(
                {
                    "type": "done",
                    "phase": "export",
                    "job_id": job_id,
                    "rows": len(rows),
                    "files": [f["name"] for f in file_entries],
                }
            )
            logger.info(
                "导出完成 job=%s rows=%s dir=%s", job_id, len(rows), out_dir
            )
        except ExportServiceError as e:
            _fail(e.detail)
        except OSError as e:
            _fail(f"文件写入失败: {e}")
        except Exception as e:  # noqa: BLE001
            # 审查第 2 轮 M6：SQLAlchemy OperationalError、门禁代码 bug 等
            # 未列举异常此前会穿透到 runner（只发「内部错误」SSE），
            # job 永久停留 running——前端轮询看不到失败、无 error 可读。
            logger.exception("导出意外异常 job=%s", job_id)
            _fail(f"导出失败: {e}")
    finally:
        session.close()


# ── 查询 ──


def list_exports(project_id: int) -> list[dict]:
    with Session(get_engine()) as session:
        if session.get(Project, project_id) is None:
            raise ExportServiceError(404, "项目不存在")
        jobs = session.exec(
            select(ExportJob)
            .where(ExportJob.project_id == project_id)
            .order_by(ExportJob.id.desc())  # type: ignore[attr-defined]
        ).all()
        return [job_dict(j) for j in jobs]


def get_export(job_id: int) -> dict:
    with Session(get_engine()) as session:
        j = session.get(ExportJob, job_id)
        if j is None:
            raise ExportServiceError(404, "导出任务不存在")
        return job_dict(j)


def get_export_file(job_id: int, name: str) -> Path:
    """下载文件：仅限该任务目录内的已知文件（路径穿越防护，设计书 §10）。"""
    with Session(get_engine()) as session:
        j = session.get(ExportJob, job_id)
        if j is None:
            raise ExportServiceError(404, "导出任务不存在")
        if not j.output_path:
            raise ExportServiceError(409, "导出目录尚未生成")
        d = Path(j.output_path)
        if not d.is_dir():
            raise ExportServiceError(409, "导出目录不存在")
        allowed = {p.name for p in d.iterdir() if p.is_file()}
        if name not in allowed or "/" in name or "\\" in name:
            raise ExportServiceError(404, f"文件不存在: {name}")
        return d / name


def preview_export(project_id: int, filters: ExportFilters) -> dict:
    """dry-run：只跑门禁统计，不写文件（导出页预览用）。"""
    rows, stats = run_gates(project_id, filters)
    split_counts = (
        apply_split(rows, filters) if rows else {"train": 0}
    )
    return {"gates": stats.as_dict(), "split": split_counts}


# ── 人工抽检标记（设计书 §9.4；审查报告 §1 决策：metadata_json._review）──


def set_review(record_id: int, approved: bool | None) -> dict:
    """标记抽检结果；approved=None 清除标记。"""
    with Session(get_engine()) as session:
        r = session.get(PromptRecord, record_id)
        if r is None:
            raise ExportServiceError(404, "记录不存在")
        try:
            meta = json.loads(r.metadata_json or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except json.JSONDecodeError:
            meta = {}
        if approved is None:
            meta.pop(REVIEW_KEY, None)
        else:
            meta[REVIEW_KEY] = {
                "approved": bool(approved),
                "reviewed_at": utcnow().isoformat(),
            }
        r.metadata_json = json.dumps(meta, ensure_ascii=False)
        r.updated_at = utcnow()
        session.add(r)
        session.commit()
        session.refresh(r)
        review = meta.get(REVIEW_KEY)
    return {"record_id": record_id, "review": review}


def review_stats(project_id: int) -> dict:
    """completed 记录的抽检分布（导出页概览）。"""
    counts = {"approved": 0, "rejected": 0, "unreviewed": 0}
    with Session(get_engine()) as session:
        if session.get(Project, project_id) is None:
            raise ExportServiceError(404, "项目不存在")
        recs = session.exec(
            select(PromptRecord).where(
                PromptRecord.project_id == project_id,
                PromptRecord.status == "completed",
            )
        ).all()
        for r in recs:
            rv = get_review(r)
            if rv is None:
                counts["unreviewed"] += 1
            elif rv.get("approved") is True:
                counts["approved"] += 1
            else:
                counts["rejected"] += 1
    return counts