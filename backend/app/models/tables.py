"""核心数据模型 — 设计书 §4.2。

时间戳约定：统一存 UTC aware datetime（SQLModel 0.0.69 默认 UTCDateTime；
SQLite 落盘无偏移、读回自动补 UTC 时区，全库一致）。
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    """UTC 当前时间（aware；SQLModel 0.0.69 默认 UTCDateTime 要求带时区）。"""
    return datetime.now(timezone.utc)


class Project(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    description: str = ""
    teacher_model: str = ""
    teacher_endpoint: str = ""
    student_model: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ImportBatch(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    source_filename: str
    source_format: str  # csv / txt / jsonl / json
    file_hash: str  # sha256
    stored_path: str  # 原始文件留存路径（设计书 §4.2）
    encoding: str = "utf-8"
    mapping_json: str = "{}"
    total_rows: int = 0
    success_rows: int = 0
    skipped_rows: int = 0
    failed_rows: int = 0
    status: str = "parsing"  # parsing/preview/committed/failed/rolled_back
    error_report_path: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class PromptRecord(SQLModel, table=True):
    # 项目内去重（设计书 §4.3：UNIQUE(project_id, prompt_hash)）
    __table_args__ = (
        UniqueConstraint("project_id", "prompt_hash", name="uq_project_prompt_hash"),
    )

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    batch_id: int | None = Field(
        default=None, foreign_key="importbatch.id", index=True
    )
    prompt_text: str
    prompt_hash: str = Field(index=True)  # sha256(prompt_text)
    system_prompt: str | None = None
    metadata_json: str = "{}"
    source_row: int | None = None
    source_file: str | None = None
    teacher_response: str | None = None
    student_response: str | None = None
    status: str = "pending"  # pending/running/completed/failed/skipped
    error_message: str | None = None
    attempt_count: int = 0
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class CollectionAttempt(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    prompt_id: int = Field(foreign_key="promptrecord.id", index=True)
    model: str
    request_json: str
    response_text: str | None = None
    raw_response_json: str | None = None
    latency_ms: int | None = None
    status: str = "success"  # success/failed/timeout
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class AppSetting(SQLModel, table=True):
    """应用级键值配置（key → value_json）。

    当前唯一使用者：全局教师模型配置（key="teacher"，见 api/settings.py）。
    API Key 不入本表——一律走 infra/secrets.py（keyring 优先）。
    """

    key: str = Field(primary_key=True)
    value_json: str = "{}"
    updated_at: datetime = Field(default_factory=utcnow)


class RecordScore(SQLModel, table=True):
    """LLM 裁判评分缓存 — 导出质量评分门禁（rubric 0-10）。

    按 (prompt_id, judge_model) 唯一：同一裁判模型不重复调用（缓存复用），
    更换裁判模型时自动重评（避免不同标准的成绩混用）。
    新表由 create_all 自动建（旧库升级无需迁移）。
    """

    __table_args__ = (
        UniqueConstraint("prompt_id", "judge_model", name="uq_prompt_judge"),
    )

    id: int | None = Field(default=None, primary_key=True)
    prompt_id: int = Field(foreign_key="promptrecord.id", index=True)
    judge_model: str = Field(index=True)
    score: float  # 0-10
    detail_json: str = "{}"  # {"reason", "judge_endpoint", "judge_model"}
    created_at: datetime = Field(default_factory=utcnow)


class QgenJob(SQLModel, table=True):
    """AI 出题生成任务 — 自然语言需求 → 教师模型分批出题 → CSV →（可选）自动入库。

    request_text 保存用户原始自然语言需求（可追溯：导出 manifest 能回溯到
    「这批题是哪句话生成的」）。新表由 create_all 自动建（旧库升级无需迁移）。
    """

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    request_text: str = ""  # 用户原始自然语言需求（留痕）
    plan_json: str = "{}"  # 解析/确认后的出题计划（总数/学科/知识点/难度配比）
    status: str = "running"  # running/completed/cancelled/failed
    total_planned: int = 0  # 计划生成总数
    generated: int = 0  # 实际写入 CSV 的题目数（去重后）
    dup_dropped: int = 0  # 与已有/新生成题目重复被丢弃的数量
    failed_batches: int = 0  # 生成失败的批次计数（不中断任务）
    model: str = ""  # 执行出题的模型
    csv_path: str = ""  # 生成的 CSV 路径（部分完成/取消时保留）
    batch_id: int | None = Field(
        default=None, foreign_key="importbatch.id"
    )  # 自动入库产生的导入批次
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class ExportJob(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    output_path: str
    filter_json: str = "{}"
    row_count: int = 0
    manifest_path: str | None = None
    status: str = "running"  # running/completed/failed
    created_at: datetime = Field(default_factory=utcnow)


class TokenUsage(SQLModel, table=True):
    """Token 用量统计 — append-only，每次模型调用一行（参照 Memora v0.14.0）。

    记录每次教师/裁判/出题调用的真实消耗（场景、项目、模型、输入/输出/
    合计/思考 tokens），供前端「用量」页展示。「思考」为模型服务返回的
    推理 token 部分（completion_tokens_details.reasoning_tokens，OpenAI
    约定，输出 tokens 的子集）。

    纯本机计量元数据，不含题目/回答内容；服务未上报 usage 时调用次数
    必记、tokens 记 0。随项目删除一并清理（外键 project.id 可空）。
    新表由 create_all 自动建（旧库升级无需迁移）。
    """

    id: int | None = Field(default=None, primary_key=True)
    project_id: int | None = Field(
        default=None, foreign_key="project.id", index=True
    )
    scene: str = Field(index=True)  # collect/judge/qgen_plan/qgen_batch
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    reasoning_tokens: int = 0  # 输出 tokens 的子集（服务未返回则 0）
    created_at: datetime = Field(default_factory=utcnow, index=True)