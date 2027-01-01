"""字段映射 — 设计书 §5.3。

规则：
- prompt 必填（csv/jsonl/json 须映射到存在的列；txt 为整行，无需映射）。
- 映射列不存在 → 整批拒绝（validate_mapping 返回错误，由 API 层 422）。
- metadata 支持多列合并为 metadata_json；include_unmapped 时未映射列一并进入。
- 映射配置随批次持久化（batch.mapping_json），便于复现。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .parsers import ParsedRow


@dataclass
class Mapping:
    prompt: str = ""  # 列名（txt 为空 = 整行）
    system_prompt: str = ""
    metadata: list[str] = field(default_factory=list)
    include_unmapped: bool = False


def validate_mapping(
    raw: dict, columns: list[str], fmt: str
) -> tuple[Mapping, list[str]]:
    """校验映射配置；返回 (Mapping, 错误列表)。错误非空 = 整批拒绝。"""
    errors: list[str] = []
    m = Mapping(
        prompt=str(raw.get("prompt") or "").strip(),
        system_prompt=str(raw.get("system_prompt") or "").strip(),
        metadata=[str(x).strip() for x in (raw.get("metadata") or []) if str(x).strip()],
        include_unmapped=bool(raw.get("include_unmapped", False)),
    )
    if fmt != "txt":
        if not m.prompt:
            errors.append("prompt 列为必填映射")
        elif m.prompt not in columns:
            errors.append(f"映射列不存在: {m.prompt}")
    for col in [m.system_prompt, *m.metadata]:
        if col and col not in columns:
            errors.append(f"映射列不存在: {col}")
    if len(set(m.metadata)) != len(m.metadata):
        errors.append("metadata 列重复")
    return m, errors


def _scalar(v: object) -> str | int | float | bool:
    if isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def extract(row: ParsedRow, m: Mapping) -> tuple[str, str | None, dict, str | None]:
    """从解析行提取 (prompt, system_prompt, metadata, error)。

    prompt 为空字符串 = 应跳过（空行/空值，由服务层计 skipped）。
    """
    if row.error:
        return "", None, {}, row.error
    data = row.data
    if data is None:
        return "", None, {}, row.error or "empty_row"
    if isinstance(data, str):
        # txt 行 / json·jsonl 纯字符串：仅 prompt
        return data.strip(), None, {}, None

    raw_prompt = data.get(m.prompt) if m.prompt else ""
    prompt = raw_prompt if isinstance(raw_prompt, str) else (
        "" if raw_prompt is None else str(raw_prompt)
    )
    prompt = prompt.strip()

    sys_raw = data.get(m.system_prompt) if m.system_prompt else None
    system_prompt = (
        sys_raw.strip()
        if isinstance(sys_raw, str) and sys_raw.strip()
        else None
    )

    meta: dict = {}
    mapped = {m.prompt, m.system_prompt, *m.metadata}
    for col in m.metadata:
        v = data.get(col)
        if v is not None:
            meta[col] = _scalar(v)
    if m.include_unmapped:
        for k, v in data.items():
            if k not in mapped and v is not None and str(k) not in meta:
                meta[str(k)] = _scalar(v)
    return prompt, system_prompt, meta, None