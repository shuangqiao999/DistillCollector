"""PII/敏感信息过滤 — 设计书 §9.4/§10。

内置正则集（中文语境优先）：手机号 / 邮箱 / 身份证号 / 银行卡号。
策略：mask（替换占位符）或 drop（整行剔除）；命中统计写入 manifest。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# 顺序敏感：先长模式（身份证 18 位）后短模式（银行卡 16-19 / 手机 11 位），
# 邮箱先行（含 @，无数字歧义）。
_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[EMAIL]"),
    (
        "id_card",
        re.compile(r"(?<!\d)\d{6}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"),
        "[ID_CARD]",
    ),
    ("bank_card", re.compile(r"(?<!\d)\d{16,19}(?!\d)"), "[BANK_CARD]"),
    ("phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[PHONE]"),
]

PII_POLICIES = ("off", "mask", "drop")


@dataclass
class PiiResult:
    text: str | None  # None = drop 策略下整行剔除
    hits: dict[str, int] = field(default_factory=dict)

    @property
    def total_hits(self) -> int:
        return sum(self.hits.values())


def scan_and_filter(text: str, policy: str) -> PiiResult:
    """按策略处理文本；policy=off 原样返回。"""
    if policy == "off":
        return PiiResult(text=text)
    hits: dict[str, int] = {}
    out = text
    for name, pattern, placeholder in _PATTERNS:
        out, n = pattern.subn(placeholder, out)
        if n:
            hits[name] = n
    if not hits:
        return PiiResult(text=text)
    if policy == "drop":
        return PiiResult(text=None, hits=hits)
    return PiiResult(text=out, hits=hits)


def has_pii(text: str) -> bool:
    return any(p.search(text) for _, p, _ in _PATTERNS)