"""校验规则 — 设计书 §5.4。

- 空 prompt（strip 后为空）→ 跳过并计入 skipped。
- 超长 prompt → 按错误策略处理（默认 record_and_continue：计 failed 并写错误报告）。
- JSON 解析失败等在解析层标记（parsers.ParsedRow.error），此处不重复。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class CheckResult:
    skip: bool = False  # 空 prompt → skipped
    fail: str | None = None  # 失败原因（非空 → failed + 错误报告）
    warning: str | None = None


def check_prompt(prompt: str, max_chars: int) -> CheckResult:
    if not prompt or not prompt.strip():
        return CheckResult(skip=True)
    if max_chars > 0 and len(prompt) > max_chars:
        return CheckResult(
            fail=f"prompt_too_long({len(prompt)}>{max_chars})"
        )
    return CheckResult()