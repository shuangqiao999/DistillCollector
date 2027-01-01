"""Token 用量统计测试 — usage 提取容错 / 客户端钩子 / 聚合 / API / 级联清理。

参照 Memora v0.14.0 计量设计：调用次数必记，tokens 以模型服务上报为准，
未上报记 0；计量为旁路，失败绝不影响主流程。
"""
from __future__ import annotations

import asyncio
import time

import httpx
from sqlmodel import Session, select

from app.domain.teacher_clients import (
    extract_ollama_usage,
    extract_openai_usage,
    make_teacher_client,
)
from app.infra.db import get_engine
from app.models.tables import TokenUsage
from app.services import collect_service, token_service
from app.services.collect_service import CollectOptions

FAST = CollectOptions(  # 退避为 0，测试不等待
    concurrency=2, qps=0, max_retries=2, timeout_s=10, backoff_base_s=0.0
)

USAGE = {
    "prompt_tokens": 10,
    "completion_tokens": 5,
    "total_tokens": 15,
    "completion_tokens_details": {"reasoning_tokens": 2},
}

# record() 接收客户端规范化后的扁平 usage（嵌套提取由 extract_* 单元测试覆盖）
REC_USAGE = {
    "prompt_tokens": 10,
    "completion_tokens": 5,
    "total_tokens": 15,
    "reasoning_tokens": 2,
}


# ── 辅助 ──


def make_project(env, name: str = "p") -> int:
    r = env.client.post(
        "/api/projects",
        json={
            "name": name,
            "teacher_model": "mock-model",
            "teacher_endpoint": "http://teacher.local/v1",
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["project"]["id"]


def add_record(pid: int, prompt: str) -> int:
    from app.domain.dedup import prompt_hash
    from app.models.tables import PromptRecord

    with Session(get_engine()) as s:
        r = PromptRecord(
            project_id=pid,
            prompt_text=prompt,
            prompt_hash=prompt_hash(prompt),
            status="pending",
        )
        s.add(r)
        s.commit()
        s.refresh(r)
        return r.id or 0


def usage_rows() -> list[TokenUsage]:
    with Session(get_engine()) as s:
        return list(s.exec(select(TokenUsage).order_by(TokenUsage.id)).all())


def wait_inactive(env, pid: int, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = env.client.get(f"/api/projects/{pid}/collect/status").json()
        if not data["active"]:
            return
        time.sleep(0.05)
    raise AssertionError("收集未在超时内结束")


def ok_with_usage(prompt: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": f"教师回答：{prompt}"}}],
            "usage": USAGE,
        },
    )


# ── 单元：usage 提取 ──


def test_extract_openai_usage() -> None:
    u = extract_openai_usage({"usage": USAGE}, "m1")
    assert u == {
        "model": "m1",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "reasoning_tokens": 2,
    }
    # 未上报 usage → 全 0（次数必记语义由调用方保证）
    assert extract_openai_usage({"choices": []}, "m1")["total_tokens"] == 0
    # 非 dict / None 容错
    assert extract_openai_usage(None, "m1")["prompt_tokens"] == 0
    # 服务端 total 优先（可能含缓存折抵）
    u = extract_openai_usage(
        {"usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 7}}, "m"
    )
    assert u["total_tokens"] == 7
    # reasoning 钳制到 completion 子集
    u = extract_openai_usage(
        {
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 2,
                "completion_tokens_details": {"reasoning_tokens": 99},
            }
        },
        "m",
    )
    assert u["reasoning_tokens"] == 2


def test_extract_ollama_usage() -> None:
    u = extract_ollama_usage({"prompt_eval_count": 20, "eval_count": 8}, "llama")
    assert u["prompt_tokens"] == 20 and u["completion_tokens"] == 8
    assert u["total_tokens"] == 28 and u["reasoning_tokens"] == 0
    assert extract_ollama_usage({}, "llama")["total_tokens"] == 0


# ── 客户端钩子 ──


def test_client_reports_usage() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return ok_with_usage("题一")

    async def run() -> str:
        client = make_teacher_client(
            "http://teacher.local/v1",
            "mock-model",
            None,
            None,
            httpx.MockTransport(handler),
            on_usage=captured.append,
        )
        try:
            text, _ = await client.complete(None, "题一")
            return text
        finally:
            await client.aclose()

    text = asyncio.run(run())
    assert text == "教师回答：题一"
    assert len(captured) == 1
    assert captured[0]["model"] == "mock-model"
    assert captured[0]["prompt_tokens"] == 10
    assert captured[0]["reasoning_tokens"] == 2


def test_usage_sink_error_does_not_break_call() -> None:
    def boom(_usage: dict) -> None:
        raise RuntimeError("计量炸了")

    def handler(request: httpx.Request) -> httpx.Response:
        return ok_with_usage("题一")

    async def run() -> str:
        client = make_teacher_client(
            "http://teacher.local/v1",
            "mock-model",
            None,
            None,
            httpx.MockTransport(handler),
            on_usage=boom,
        )
        try:
            text, _ = await client.complete(None, "题一")
            return text
        finally:
            await client.aclose()

    assert asyncio.run(run()) == "教师回答：题一"  # 旁路失败不影响主流程


# ── 服务：record + summary 聚合 ──


def test_record_and_summary(env) -> None:
    pid = make_project(env, "用量p")
    token_service.record("collect", pid, REC_USAGE)
    token_service.record(
        "collect", pid, {"prompt_tokens": 4, "completion_tokens": 6}
    )  # total 缺失 → p+c 兜底
    token_service.record("judge", None, {"prompt_tokens": 1, "completion_tokens": 1})

    s = token_service.summary()
    assert s["totals"] == {
        "calls": 3,
        "prompt_tokens": 15,
        "completion_tokens": 12,
        "total_tokens": 27,
        "reasoning_tokens": 2,
    }
    scenes = {r["scene"]: r for r in s["scenes"]}
    assert scenes["collect"]["calls"] == 2 and scenes["judge"]["calls"] == 1
    # 按天：今天必有一条
    today = time.strftime("%Y-%m-%d")
    assert any(d["date"] == today for d in s["daily"])
    # 最近明细：新→旧，含 project_id（最后一条 judge 记录无项目）
    assert s["recent"][0]["project_id"] is None
    assert s["recent"][1]["project_id"] == pid
    assert len(s["recent"]) == 3


def test_record_sanitizes_scene(env) -> None:
    token_service.record("x" * 40, None, REC_USAGE)
    rows = usage_rows()
    assert rows[-1].scene == "x" * 32  # 场景名截断护栏
    # reasoning 钳制：超过 completion 的部分截断
    token_service.record(
        "collect",
        None,
        {"prompt_tokens": 1, "completion_tokens": 2, "reasoning_tokens": 50},
    )
    rows = usage_rows()
    assert rows[-1].reasoning_tokens == 2


# ── API ──


def test_api_usage(env) -> None:
    r = env.client.get("/api/usage")
    assert r.status_code == 200
    s = r.json()
    assert s["totals"]["calls"] == 0 and s["scenes"] == [] and s["recent"] == []

    token_service.record("qgen_plan", None, REC_USAGE)
    s = env.client.get("/api/usage").json()
    assert s["totals"]["calls"] == 1
    assert s["scenes"][0]["scene"] == "qgen_plan"


# ── 集成：收集链路真实记账 ──


def test_collect_records_usage(env) -> None:
    pid = make_project(env, "收集记账")
    add_record(pid, "题一")
    add_record(pid, "题二")
    result = collect_service.start_collection(
        pid,
        FAST,
        transport=httpx.MockTransport(lambda req: ok_with_usage("题")),
    )
    assert result["queued"] == 2
    wait_inactive(env, pid)

    rows = [r for r in usage_rows() if r.project_id == pid]
    assert len(rows) == 2
    assert all(r.scene == "collect" for r in rows)
    assert all(r.model == "mock-model" for r in rows)
    assert sum(r.prompt_tokens for r in rows) == 20
    assert sum(r.reasoning_tokens for r in rows) == 4

    s = env.client.get("/api/usage").json()
    assert s["totals"]["calls"] == 2
    assert s["scenes"][0]["scene"] == "collect"


# ── 级联清理 ──


def test_delete_project_cascades_tokens(env) -> None:
    pid = make_project(env, "删项目清用量")
    token_service.record("collect", pid, REC_USAGE)
    token_service.record("judge", pid, REC_USAGE)

    r = env.client.delete(f"/api/projects/{pid}")
    assert r.status_code == 200, r.text
    assert r.json()["deleted"]["tokens"] == 2
    assert usage_rows() == []