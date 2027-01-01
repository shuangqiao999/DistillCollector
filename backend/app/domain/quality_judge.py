"""LLM 裁判质量评分 — 导出质量门禁扩展（对齐行业实践：自动评分代替逐条人审）。

设计要点：
- 裁判模型按固定 rubric（0-10 整数）给教师响应打分，导出门禁按阈值剔除；
  人工只抽检边界样本（复核页），大规模数据靠自动评分把关。
- 复用 TeacherClient 基建：make_teacher_client 支持 OpenAI 兼容 / Ollama 原生。
- 严格 JSON 输出 + 健壮解析（代码围栏、前后杂讯、字符串分数均可解析）。
- 单条失败不中断整批：失败记录由调用方决定去留（导出门禁选择保留并计数）。
- 评分缓存持久化在 RecordScore 表（export_service.apply_score_gate 负责），
  本模块无 DB 依赖，transport 参数供测试注入 MockTransport。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field

import httpx

from .teacher_clients import TeacherAPIError, make_teacher_client

logger = logging.getLogger("distill.judge")

# 裁判上下文截断上限（控制成本与上下文溢出；题目/响应各截断）
MAX_INPUT_CHARS = 12_000

JUDGE_SYSTEM = "你是一名严格的数据质量评审员。你只输出一行 JSON，不输出任何其他内容。"

JUDGE_PROMPT_TEMPLATE = """请评估下面「教师模型」对题目的解答质量。该数据将用于蒸馏/微调训练，质量不合格的数据会误导学生模型。

评分标准（0-10 的整数）：
- 9-10：解答完全正确、步骤完整、表述清晰，可直接用于训练
- 7-8：结论正确、主体步骤完整，存在小瑕疵（笔误、个别步骤跳跃）
- 5-6：部分正确或步骤明显不完整，存在误导学生的风险
- 3-4：结论错误或存在大面积缺陷
- 0-2：答非所问、无效内容、乱码或拒绝作答

输出要求：只输出一行 JSON，格式为 {{"score": <0-10 的整数>, "reason": "<一句话理由>"}}

【题目】
{question}

【教师解答】
{response}
"""

# 从响应文本中提取第一个 {...}（容忍 markdown 围栏与前后杂讯）
_JSON_OBJ_RE = re.compile(r"\{[^{}]*\}", re.S)


def parse_judge_response(text: str) -> tuple[float, str] | None:
    """解析裁判响应为 (score, reason)；无法解析返回 None。

    容错顺序：整体 JSON → 剥代码围栏 → 提取第一个 {...}。
    分数接受数字与数字字符串（"8"）；布尔值不接受（True 不是分数）。
    """
    t = (text or "").strip()
    if not t:
        return None
    candidates = [t]
    if t.startswith("```"):
        fenced = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        fenced = re.sub(r"\s*```$", "", fenced)
        if fenced != t:
            candidates.append(fenced.strip())
    m = _JSON_OBJ_RE.search(t)
    if m:
        candidates.append(m.group(0))
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if not isinstance(obj, dict) or "score" not in obj:
            continue
        raw = obj.get("score")
        score: float | None = None
        if isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            score = float(raw)
        elif isinstance(raw, str):
            try:
                score = float(raw.strip())
            except ValueError:
                continue
        if score is None:
            continue
        reason = obj.get("reason")
        reason = str(reason).strip() if reason is not None else ""
        return score, reason[:500]
    return None


async def judge_one(
    client, system: str | None, prompt: str, response: str
) -> tuple[float, str]:
    """单次评分调用；返回 (score, reason)。解析失败/分数越界抛 TeacherAPIError。"""
    question = (prompt or "")[:MAX_INPUT_CHARS]
    resp = (response or "")[:MAX_INPUT_CHARS]
    user = JUDGE_PROMPT_TEMPLATE.format(question=question, response=resp)
    text, _ = await client.complete(system, user)
    parsed = parse_judge_response(text)
    if parsed is None:
        raise TeacherAPIError(f"裁判响应无法解析: {text[:120]!r}", retryable=False)
    score, reason = parsed
    if not (0 <= score <= 10):
        raise TeacherAPIError(
            f"裁判分数越界: {score}（rubric 为 0-10）", retryable=False
        )
    return score, reason


async def _judge_with_retry(client, item: JudgeItem) -> tuple[float, str]:
    """可重试错误（5xx/429/网络）单次退避重试；配置类错误不重试。"""
    try:
        return await judge_one(client, item.system, item.prompt, item.response)
    except TeacherAPIError as e:
        if not e.retryable:
            raise
        await asyncio.sleep(0.5)
        return await judge_one(client, item.system, item.prompt, item.response)


@dataclass
class JudgeItem:
    record_id: int
    prompt: str
    system: str | None = None
    response: str = ""


@dataclass
class ScoreBatchResult:
    scores: dict[int, tuple[float, str]] = field(default_factory=dict)
    failed: dict[int, str] = field(default_factory=dict)


async def score_items(
    items: list[JudgeItem],
    *,
    endpoint: str,
    model: str,
    api_key: str | None = None,
    concurrency: int = 3,
    timeout_s: float | None = None,
    publish=None,
    transport: httpx.BaseTransport | None = None,
    on_usage=None,
) -> ScoreBatchResult:
    """并发批量评分（信号量限流）；逐条发进度事件，单条失败计入 failed。

    publish 回调收到 {"type":"progress","phase":"scoring","processed","total","failed"}。
    on_usage：token 用量上报钩子（透传给客户端；调用方绑定场景与项目）。
    """
    result = ScoreBatchResult()
    if not items:
        return result
    client = make_teacher_client(
        endpoint, model, api_key, timeout_s, transport, on_usage
    )
    sem = asyncio.Semaphore(max(1, min(concurrency, 10)))
    lock = asyncio.Lock()
    done = 0

    async def one(item: JudgeItem) -> None:
        nonlocal done
        async with sem:
            score: tuple[float, str] | None = None
            err: str | None = None
            try:
                score = await _judge_with_retry(client, item)
            except Exception as e:  # noqa: BLE001 — 单条失败不中断整批
                err = str(e)
            async with lock:
                done += 1
                if score is not None:
                    result.scores[item.record_id] = score
                else:
                    result.failed[item.record_id] = (err or "未知错误")[:300]
                if publish:
                    publish(
                        {
                            "type": "progress",
                            "phase": "scoring",
                            "processed": done,
                            "total": len(items),
                            "failed": len(result.failed),
                        }
                    )

    try:
        await asyncio.gather(*(one(it) for it in items))
    finally:
        await client.aclose()
    return result