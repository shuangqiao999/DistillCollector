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


class ExportJob(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    output_path: str
    filter_json: str = "{}"
    row_count: int = 0
    manifest_path: str | None = None
    status: str = "running"  # running/completed/failed
    created_at: datetime = Field(default_factory=utcnow)