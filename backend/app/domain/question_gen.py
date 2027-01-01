"""AI 出题生成 — 题集来源扩展：自然语言需求 → 教师模型分批出题。

设计要点（与裁判评分门禁同构的工程决策）：
- 两阶段：需求解析（单次调用 → 结构化计划，用户可编辑确认）→ 分批生成
  （每批 BATCH_SIZE 题，单次调用质量最稳；批间带「避免重复」样例）。
- 严格 JSON 输出 + 健壮解析（代码围栏、前后杂讯、嵌套对象/数组的平衡扫描）。
- 复用 TeacherClient 基建（OpenAI 兼容 / Ollama 原生）；transport 供测试注入。
- 本模块无 DB 依赖；任务编排/CSV 落盘/自动入库在 services/qgen_service.py。
"""
from __future__ import annotations

import json
import re
from typing import Any

# 单次调用的出题批大小（过大→输出截断/质量下降；过小→调用次数爆炸）
BATCH_SIZE = 20
# 单次任务生成上限（成本护栏：5000 题 ≈ 250 次调用）
MAX_TOTAL = 5000

# ── 阶段一：自然语言 → 出题计划 ──

PLAN_SYSTEM = "你是一名专业的题库策划。你只输出一行 JSON（可含换行的紧凑 JSON），不输出任何其他内容。"

PLAN_PROMPT_TEMPLATE = """请把下面的出题需求解析为结构化出题计划。

【用户需求】
{request}

输出要求：只输出 JSON 对象，格式如下（字段值按需求合理推断，缺失项用默认值）：
{{"total": <总题数,正整数>, "subject": "<学科,如 高中数学>", "style": "<题型风格,如 解答题/填空题/选择论证混合,不限则空字符串>", "extra": "<其他补充要求,没有则空字符串>", "topics": [{{"name": "<知识点名>", "count": <该知识点题数>}}], "difficulty": {{"易": <权重>, "中": <权重>, "难": <权重>}}}}

规则：
1. topics 的 count 之和应等于 total；用户未指定知识点划分时，按学科常识划分 3-8 个核心知识点并分配题数。
2. difficulty 是相对权重（如 30/50/20），不必归一化；用户未指定时默认 {{"易": 30, "中": 50, "难": 20}}。
3. total 必须是正整数；用户说「一批」「若干」等模糊量时取 50。
4. 只输出 JSON，不要解释。
"""

# ── 阶段二：分批出题 ──

BATCH_SYSTEM = "你是一名严谨的出题教师。你只输出 JSON 数组，不输出任何其他内容。"

BATCH_PROMPT_TEMPLATE = """请按以下计划出 {batch_size} 道题（第 {batch_index}/{batch_total} 批）。

【学科】{subject}
【题型风格】{style}
【难度配比】本批：易 {n_easy} 题、中 {n_mid} 题、难 {n_hard} 题
【知识点配额】{topic_quotas}
【补充要求】{extra}

出题要求：
1. 每题独立完整：含全部已知条件，不依赖外部材料（不出现「如图」「见上题」）；可直接作为提示词使用。
2. 难度严格按配比：易=基础概念直接应用；中=多步骤综合运用；难=压轴题/多知识点交叉/需要深入分析。
3. 题目之间不得重复或高度相似。
4. 避免与以下已有题目重复：
{avoid}

只输出 JSON 数组，每个元素形如 {{"question": "<题目文本>", "difficulty": "易|中|难", "topic": "<知识点>"}}，不要输出其他内容。
"""

_AVOID_SAMPLE_COUNT = 12  # 批间防重复样例条数（控制 prompt 长度）

# ── 健壮 JSON 提取（平衡扫描：支持嵌套对象/数组与字符串内括号）──


def _extract_balanced(text: str, open_ch: str, close_ch: str) -> str | None:
    """从文本中提取第一个括号平衡的片段（容忍围栏与前后杂讯）。"""
    start = text.find(open_ch)
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


def parse_plan(text: str) -> dict | None:
    """解析需求解析响应为计划 dict；无法解析返回 None。

    容错顺序：剥围栏整体解析 → 平衡扫描提取第一个 {...}。
    """
    t = (text or "").strip()
    if not t:
        return None
    candidates: list[str] = [t]
    fenced = _strip_fences(t)
    if fenced and fenced != t:
        candidates.append(fenced)
    frag = _extract_balanced(t, "{", "}")
    if frag:
        candidates.append(frag)
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def parse_questions(text: str) -> list[dict] | None:
    """解析出题批响应为题目列表；无法解析返回 None。

    每项至少含非空 question 字符串；difficulty/topic 缺失由调用方兜底。
    """
    t = (text or "").strip()
    if not t:
        return None
    candidates: list[str] = [t]
    fenced = _strip_fences(t)
    if fenced and fenced != t:
        candidates.append(fenced)
    frag = _extract_balanced(t, "[", "]")
    if frag:
        candidates.append(frag)
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if not isinstance(obj, list):
            continue
        items: list[dict] = []
        for el in obj:
            if not isinstance(el, dict):
                continue
            q = el.get("question")
            if not isinstance(q, str) or not q.strip():
                continue
            item: dict[str, Any] = {"question": q.strip()}
            d = el.get("difficulty")
            item["difficulty"] = normalize_difficulty(str(d)) if d else "中"
            tp = el.get("topic")
            item["topic"] = str(tp).strip()[:100] if tp else ""
            items.append(item)
        if items:
            return items
    return None


def normalize_difficulty(raw: str) -> str:
    """难度归一化到 易/中/难（模型可能输出 简单/困难/easy/hard 等变体）。"""
    s = (raw or "").strip().lower()
    if not s:
        return "中"
    if "难" in s or s in {"hard", "high", "difficult"}:
        return "难"
    if "易" in s or "简单" in s or "容易" in s or s in {"easy", "low", "simple"}:
        return "易"
    return "中"


def build_batch_prompt(
    *,
    plan: dict,
    batch_index: int,
    batch_total: int,
    quotas: dict,
    avoid: list[str],
) -> str:
    """构造单批出题 prompt。quotas: {batch_size, n_easy, n_mid, n_hard, topic_quotas}。"""
    topic_quotas = "、".join(
        f"{name} {count} 题" for name, count in quotas["topic_names"]
    )
    avoid_text = (
        "\n".join(f"- {q[:120]}" for q in avoid[-_AVOID_SAMPLE_COUNT:])
        if avoid
        else "（本批为首批，无已有题目）"
    )
    return BATCH_PROMPT_TEMPLATE.format(
        batch_size=quotas["batch_size"],
        batch_index=batch_index,
        batch_total=batch_total,
        subject=plan.get("subject") or "综合",
        style=plan.get("style") or "不限",
        n_easy=quotas["n_easy"],
        n_mid=quotas["n_mid"],
        n_hard=quotas["n_hard"],
        topic_quotas=topic_quotas,
        extra=plan.get("extra") or "无",
        avoid=avoid_text,
    )


def allocate_counts(total: int, weights: dict[str, int]) -> dict[str, int]:
    """按权重把 total 分配到各键（最大余数法，保证总和恰为 total）。"""
    keys = list(weights.keys())
    wsum = sum(max(0, weights[k]) for k in keys)
    if not keys or wsum <= 0:
        # 权重全无效 → 均分
        base = total // len(keys) if keys else 0
        out = {k: base for k in keys}
        if keys:
            out[keys[0]] += total - base * len(keys)
        return out
    raw = {k: total * max(0, weights[k]) / wsum for k in keys}
    out = {k: int(raw[k]) for k in keys}
    rem = total - sum(out.values())
    # 余数按小数部分从大到小分配
    order = sorted(keys, key=lambda k: raw[k] - int(raw[k]), reverse=True)
    for k in order[:rem]:
        out[k] += 1
    return out
