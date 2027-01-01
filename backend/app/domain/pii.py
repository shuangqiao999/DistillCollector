"""PII/敏感信息过滤 — 设计书 §9.4/§10。

内置正则集（中文语境优先）：手机号 / 邮箱 / 身份证号 / 银行卡号。
策略：mask（替换占位符）或 drop（整行剔除）；命中统计写入 manifest。

审查第 2 轮 L3 取舍说明：
- 身份证在正则基础上叠加 GB 11643 校验位验证，消除「18 位订单号/流水号」
  这类一大类误报；
- 银行卡（16-19 位）无公开校验位方案，Luhn 也会放行部分合法流水号——
  保持正则匹配。mask 策略下仅为过度脱敏（可接受）；**drop 策略会整行
  静默剔除含长数字序列的样本，存在误杀风险**（manifest 的 pii 统计可追溯）。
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

# GB 11643 校验位（审查第 2 轮 L3）：加权因子 × 前 17 位，模 11 映射校验码
_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK_CODES = "10X98765432"


def _id_card_valid(candidate: str) -> bool:
    """18 位身份证号校验位验证；不合法 → 视为误报（订单号/流水号等）。"""
    total = sum(int(c) * w for c, w in zip(candidate[:17], _ID_WEIGHTS))
    return _ID_CHECK_CODES[total % 11] == candidate[17].upper()


def _mask_id_card(text: str) -> tuple[str, int]:
    """仅替换校验位合法的身份证候选（审查第 2 轮 L3）。"""
    out = text
    n = 0
    for m in _PATTERNS[1][1].finditer(text):
        if _id_card_valid(m.group(0)):
            out = out.replace(m.group(0), "[ID_CARD]", 1)
            n += 1
    return out, n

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
        if name == "id_card":
            # 校验位验证后再脱敏（审查第 2 轮 L3：消除长数字串误报）
            out, n = _mask_id_card(out)
        else:
            out, n = pattern.subn(placeholder, out)
        if n:
            hits[name] = n
    if not hits:
        return PiiResult(text=text)
    if policy == "drop":
        return PiiResult(text=None, hits=hits)
    return PiiResult(text=out, hits=hits)


def has_pii(text: str) -> bool:
    """是否含 PII（身份证按校验位过滤后判定，与 scan_and_filter 口径一致）。"""
    for name, pattern, _ in _PATTERNS:
        if name == "id_card":
            masked, n = _mask_id_card(text)
            if n:
                return True
        elif pattern.search(text):
            return True
    return False