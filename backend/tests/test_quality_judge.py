"""LLM 裁判评分门禁测试 — 解析容错/阈值剔除/缓存复用/失败保留/API E2E。

评分门禁（导出扩展）：score_min 启用时，对通过廉价门禁的记录调用裁判模型
按 rubric 0-10 打分，低于阈值剔除；评分按 (prompt_id, judge_model) 缓存。
教师端用 MockTransport（服务级）与本地假服务器（E2E）两种形态。
"""
from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from sqlmodel import Session, select

from app.domain.dedup import prompt_hash
from app.domain.quality_judge import (
    JudgeItem,
    judge_one,
    parse_judge_response,
    score_items,
)
from app.domain.teacher_clients import TeacherAPIError
from app.infra.db import get_engine
from app.models.tables import PromptRecord, RecordScore
from app.services import export_service
from app.services.export_service import (
    ExportFilters,
    ExportServiceError,
    apply_score_gate,
    run_gates,
)

ENDPOINT = "http://teacher.local/v1"
MODEL = "mock-model"

_QUESTION_RE = re.compile(r"【题目】\n(.*?)\n\n【教师解答】", re.S)


# ── 辅助 ──


def make_project(env, name: str = "p", endpoint: str = ENDPOINT, model: str = MODEL) -> int:
    r = env.client.post(
        "/api/projects",
        json={"name": name, "teacher_model": model, "teacher_endpoint": endpoint},
    )
    assert r.status_code == 201, r.text
    return r.json()["project"]["id"]


def add_completed(pid: int, items: list[tuple[str, str]]) -> list[int]:
    """(prompt, response) → completed 记录（响应互异，避免去重门禁）。"""
    ids = []
    with Session(get_engine()) as s:
        for prompt, resp in items:
            r = PromptRecord(
                project_id=pid,
                prompt_text=prompt,
                prompt_hash=prompt_hash(prompt),
                teacher_response=resp,
                metadata_json="{}",
                status="completed",
            )
            s.add(r)
            s.commit()
            s.refresh(r)
            ids.append(r.id)
    return ids


def question_of(request: httpx.Request) -> str:
    body = json.loads(request.content)
    content = body["messages"][-1]["content"]
    m = _QUESTION_RE.search(content)
    return m.group(1) if m else content


def judge_transport(
    score_map: dict[str, float], calls: list | None = None
) -> httpx.MockTransport:
    """按题目内容返回分数的 Mock 裁判（OpenAI 兼容形态）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        q = question_of(request)
        score = score_map.get(q, 8.0)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps({"score": score, "reason": "mock"})}}
                ]
            },
        )

    return httpx.MockTransport(handler)


def rows_of(pid: int, filters: ExportFilters | None = None):
    rows, _ = run_gates(pid, filters or ExportFilters())
    return rows


def cached_scores(pid: int, model: str = MODEL) -> dict[int, float]:
    with Session(get_engine()) as s:
        return {
            r.prompt_id: r.score
            for r in s.exec(
                select(RecordScore).where(RecordScore.judge_model == model)
            ).all()
        }


# ── 解析容错（单元）──


def test_parse_judge_response_variants() -> None:
    assert parse_judge_response('{"score": 8, "reason": "好"}') == (8.0, "好")
    # markdown 围栏
    fenced = '```json\n{"score": 3, "reason": "差"}\n```'
    assert parse_judge_response(fenced) == (3.0, "差")
    # 前后杂讯
    noisy = '好的，评估如下：{"score": 9, "reason": "完整"} 以上。'
    assert parse_judge_response(noisy) == (9.0, "完整")
    # 字符串分数
    assert parse_judge_response('{"score": "7", "reason": "x"}') == (7.0, "x")
    # 布尔不是分数 / 缺 score / 空文本 / 非 JSON
    assert parse_judge_response('{"score": true}') is None
    assert parse_judge_response('{"reason": "无分数"}') is None
    assert parse_judge_response("") is None
    assert parse_judge_response("完全不是 JSON") is None


class _FakeClient:
    def __init__(self, text: str):
        self.text = text

    async def complete(self, system, prompt):
        return self.text, "{}"

    async def aclose(self):
        pass


def test_judge_one_bounds_and_garbage() -> None:
    import asyncio

    score, reason = asyncio.run(
        judge_one(_FakeClient('{"score": 10, "reason": "满分"}'), None, "题", "答")
    )
    assert (score, reason) == (10.0, "满分")

    with pytest.raises(TeacherAPIError):
        asyncio.run(judge_one(_FakeClient("乱码"), None, "题", "答"))
    with pytest.raises(TeacherAPIError):
        asyncio.run(judge_one(_FakeClient('{"score": 11}'), None, "题", "答"))


def test_score_items_concurrency_and_failure() -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        q = question_of(request)
        if q == "坏题":
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"score": 9}'}}]},
        )

    items = [
        JudgeItem(record_id=1, prompt="好题一", response="答"),
        JudgeItem(record_id=2, prompt="坏题", response="答"),
        JudgeItem(record_id=3, prompt="好题二", response="答"),
    ]
    result = asyncio.run(
        score_items(items, endpoint=ENDPOINT, model=MODEL, transport=httpx.MockTransport(handler))
    )
    assert set(result.scores) == {1, 3}
    assert set(result.failed) == {2}
    # 500 可重试 → 坏题被调用 2 次（初次 + 重试）
    assert result.failed[2]


# ── 评分门禁（服务级，MockTransport）──


def test_score_gate_filters_below_threshold(env) -> None:
    pid = make_project(env)
    add_completed(
        pid,
        [
            ("题A", "解答A完整"),
            ("题B", "解答B有误"),
            ("题C", "解答C完整"),
        ],
    )
    rows = rows_of(pid)
    assert len(rows) == 3
    filters = ExportFilters(score_min=7.0)
    result = apply_score_gate(
        pid,
        rows,
        filters,
        transport=judge_transport({"题A": 9.0, "题B": 4.0, "题C": 8.0}),
    )
    assert result.enabled and result.judged == 3 and result.dropped == 1
    assert result.failed == 0
    assert [r.prompt_text for r in rows] == ["题A", "题C"]  # 原地剔除
    assert result.avg == 8.5  # (9+8)/2
    # 评分持久化（缓存）
    assert len(cached_scores(pid)) == 3


def test_score_gate_cache_reuse(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A"), ("题B", "解答B")])
    filters = ExportFilters(score_min=5.0)
    calls: list = []
    r1 = apply_score_gate(
        pid, rows_of(pid), filters, transport=judge_transport({"题A": 9, "题B": 9}, calls)
    )
    assert (r1.judged, r1.cache_hits) == (2, 0)
    assert len(calls) == 2
    # 第二次导出：同裁判全部命中缓存，零调用
    r2 = apply_score_gate(
        pid, rows_of(pid), filters, transport=judge_transport({}, calls)
    )
    assert (r2.judged, r2.cache_hits) == (0, 2)
    assert len(calls) == 2  # 无新增调用


def test_score_gate_rejudges_on_model_change(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A")])
    calls: list = []
    f1 = ExportFilters(score_min=5.0)
    apply_score_gate(pid, rows_of(pid), f1, transport=judge_transport({"题A": 9}, calls))
    # 换裁判模型 → 缓存不通用，重新评分
    f2 = ExportFilters(score_min=5.0, judge_model="other-judge")
    r = apply_score_gate(
        pid, rows_of(pid), f2, transport=judge_transport({"题A": 2}, calls)
    )
    assert r.judged == 1 and r.cache_hits == 0
    assert len(calls) == 2
    cs = cached_scores(pid, "other-judge")
    assert cs and set(cs.values()) == {2.0}


def test_score_gate_judge_failure_keeps_record(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A")])
    rows = rows_of(pid)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "down"})

    result = apply_score_gate(
        pid, rows, ExportFilters(score_min=7.0), transport=httpx.MockTransport(handler)
    )
    # 裁判故障不删数据：保留 + 计数告警
    assert result.failed == 1 and result.dropped == 0
    assert len(rows) == 1


def test_score_gate_disabled_is_noop(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A")])
    rows = rows_of(pid)
    calls: list = []
    result = apply_score_gate(
        pid, rows, ExportFilters(), transport=judge_transport({}, calls)
    )
    assert not result.enabled and len(rows) == 1 and calls == []


def test_score_gate_requires_judge_config(env) -> None:
    pid = env.client.post("/api/projects", json={"name": "bare"}).json()["project"]["id"]
    add_completed(pid, [("题A", "解答A")])
    rows = rows_of(pid)
    with pytest.raises(ExportServiceError) as ei:
        apply_score_gate(pid, rows, ExportFilters(score_min=7.0))
    assert ei.value.status_code == 422


def test_score_gate_judge_override_uses_request_config(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A")])
    rows = rows_of(pid)
    calls: list = []
    result = apply_score_gate(
        pid,
        rows,
        ExportFilters(score_min=7.0, judge_endpoint="http://judge.local/v1", judge_model="judge-x"),
        transport=judge_transport({"题A": 9}, calls),
    )
    assert result.judge_endpoint == "http://judge.local/v1"
    assert result.judge_model == "judge-x"
    assert not result.self_judging
    assert calls and json.loads(calls[0].content)["model"] == "judge-x"


def test_score_gate_self_judging_flag(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A")])
    result = apply_score_gate(
        pid, rows_of(pid), ExportFilters(score_min=7.0), transport=judge_transport({"题A": 9})
    )
    assert result.self_judging  # 未指定裁判 → 回退项目教师配置


# ── API E2E（本地假服务器）──


class _FakeJudge(BaseHTTPRequestHandler):
    """本地假裁判：按题目返回预设分数（E2E 走真实 httpx 链路）。"""

    scores = {"题A": 9.0, "题B": 3.0}

    def log_message(self, *args):  # 静默
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length))
        content = body["messages"][-1]["content"]
        m = re.search(r"【题目】\n(.*?)\n\n【教师解答】", content, re.S)
        q = m.group(1) if m else ""
        score = self.scores.get(q, 8.0)
        payload = json.dumps(
            {"choices": [{"message": {"content": json.dumps({"score": score, "reason": "e2e"})}}]}
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def wait_job(env, job_id: int, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        d = env.client.get(f"/api/exports/{job_id}")
        assert d.status_code == 200, d.text
        data = d.json()
        if data["status"] != "running":
            return data
        time.sleep(0.05)
    raise AssertionError("导出未在超时内结束")


def test_export_api_score_gate_e2e(env) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeJudge)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        pid = make_project(env, endpoint=f"http://127.0.0.1:{port}/v1")
        add_completed(pid, [("题A", "解答A"), ("题B", "解答B")])
        r = env.client.post(
            f"/api/projects/{pid}/exports",
            json={"score_min": 7.0, "judge_api_key": "sk-secret-e2e"},
        )
        assert r.status_code == 202, r.text
        job = wait_job(env, r.json()["id"])
        assert job["status"] == "completed"
        assert job["row_count"] == 1  # 题B（3 分）被剔除

        from pathlib import Path

        manifest = json.loads(Path(job["manifest_path"]).read_text(encoding="utf-8"))
        assert manifest["scoring"]["enabled"] is True
        assert manifest["scoring"]["dropped"] == 1
        assert manifest["scoring"]["judged"] == 2
        assert manifest["scoring"]["self_judging"] is True
        assert manifest["gates"]["judge"]["dropped"] == 1
        assert manifest["gates"]["final"] == 1
        # API Key 只写不落盘：manifest 与任务 filters 均无明文
        text = Path(job["manifest_path"]).read_text(encoding="utf-8")
        assert "sk-secret-e2e" not in text
        assert job["filters"]["judge_api_key"] == "***"
    finally:
        server.shutdown()
        server.server_close()


def test_preview_scoring_candidates(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A"), ("题B", "解答B")])
    r = env.client.post(
        f"/api/projects/{pid}/exports/preview", json={"score_min": 7.0}
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["scoring"]["enabled"] is True
    assert data["scoring"]["candidates"] == 2
    assert data["scoring"]["judge_model"] == MODEL
    # 未启用评分：无 scoring 段
    r2 = env.client.post(f"/api/projects/{pid}/exports/preview", json={})
    assert "scoring" not in r2.json()


def test_export_score_min_validation(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A")])
    r = env.client.post(
        f"/api/projects/{pid}/exports", json={"score_min": 11}
    )
    assert r.status_code == 422


# ── 全局裁判配置（运动员 ≠ 裁判）──


def test_judge_settings_crud(env) -> None:
    # 初始为空
    r = env.client.get("/api/settings/judge")
    assert r.status_code == 200
    s = r.json()["settings"]
    assert s["base_url"] == "" and s["model"] == "" and s["has_api_key"] is False

    # 保存（含模型列表缓存；api_key 只写不读回）
    r = env.client.put(
        "/api/settings/judge",
        json={
            "provider": "deepseek",
            "base_url": "",  # 预设回退默认端点
            "model": "deepseek-chat",
            "api_key": "sk-judge-1",
            "models": ["deepseek-chat", "deepseek-r1"],
        },
    )
    assert r.status_code == 200
    s = r.json()["settings"]
    assert s["provider"] == "deepseek"
    assert s["base_url"]  # 预设默认端点已回填
    assert s["model"] == "deepseek-chat"
    assert s["models"] == ["deepseek-chat", "deepseek-r1"]
    assert s["has_api_key"] is True

    # 再保存：api_key=None → 不修改（has_api_key 保持）
    r = env.client.put("/api/settings/judge", json={"model": "deepseek-r1"})
    s = r.json()["settings"]
    assert s["model"] == "deepseek-r1" and s["has_api_key"] is True

    # api_key="" → 清除
    r = env.client.put("/api/settings/judge", json={"api_key": ""})
    assert r.json()["settings"]["has_api_key"] is False

    # 教师配置不受影响（分库隔离）
    t = env.client.get("/api/settings/teacher").json()["settings"]
    assert t["model"] == ""


def test_score_gate_auto_prefers_global(env) -> None:
    """auto（默认）：已配置全局裁判 → 自动用裁判（运动员 ≠ 裁判）。"""
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A")])
    r = env.client.put(
        "/api/settings/judge",
        json={"base_url": "http://judge.global/v1", "model": "global-judge"},
    )
    assert r.status_code == 200
    rows = rows_of(pid)
    calls: list = []
    result = apply_score_gate(
        pid,
        rows,
        ExportFilters(score_min=7.0),  # judge_source 缺省 = auto
        transport=judge_transport({"题A": 9}, calls),
    )
    assert result.judge_source == "global"  # 解析后来源留痕
    assert result.judge_endpoint == "http://judge.global/v1"
    assert result.judge_model == "global-judge"
    assert not result.self_judging
    assert calls and json.loads(calls[0].content)["model"] == "global-judge"


def test_score_gate_auto_falls_back_to_teacher(env) -> None:
    """auto：未配置全局裁判 → 回退项目教师模型（单模型用户零配置可用）。"""
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A")])
    calls: list = []
    result = apply_score_gate(
        pid,
        rows_of(pid),
        ExportFilters(score_min=7.0),
        transport=judge_transport({"题A": 9}, calls),
    )
    assert result.judge_source == "teacher"
    assert result.judge_endpoint == ENDPOINT
    assert result.judge_model == MODEL
    assert result.self_judging  # 运动员 == 裁判（manifest 留痕）
    assert calls


def test_score_gate_custom_source(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A")])
    # 缺字段 → 422
    with pytest.raises(ExportServiceError) as ei:
        apply_score_gate(
            pid,
            rows_of(pid),
            ExportFilters(score_min=7.0, judge_source="custom", judge_model="x"),
        )
    assert ei.value.status_code == 422
    # 完整字段 → 用自定义端点
    calls: list = []
    result = apply_score_gate(
        pid,
        rows_of(pid),
        ExportFilters(
            score_min=7.0,
            judge_source="custom",
            judge_endpoint="http://judge.custom/v1",
            judge_model="judge-x",
        ),
        transport=judge_transport({"题A": 9}, calls),
    )
    assert result.judge_source == "custom"
    assert result.judge_endpoint == "http://judge.custom/v1"
    assert result.judge_model == "judge-x"
    assert not result.self_judging


def test_score_gate_invalid_source(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题A", "解答A")])
    for bad in ("xxx", "global"):  # global 已并入 auto（不再单独存在）
        with pytest.raises(ExportServiceError) as ei:
            apply_score_gate(
                pid, rows_of(pid), ExportFilters(score_min=7.0, judge_source=bad)
            )
        assert ei.value.status_code == 422


def test_export_api_judge_source_e2e(env) -> None:
    """API 全链路：全局裁判配置 + score_min 导出。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeJudge)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        pid = make_project(env, endpoint=f"http://127.0.0.1:{port}/v1")
        add_completed(pid, [("题A", "解答A"), ("题B", "解答B")])
        r = env.client.put(
            "/api/settings/judge",
            json={"base_url": f"http://127.0.0.1:{port}/v1", "model": "judge-m"},
        )
        assert r.status_code == 200
        r = env.client.post(
            f"/api/projects/{pid}/exports",
            json={"score_min": 7.0},  # judge_source 缺省 = auto → 用已配置的全局裁判
        )
        assert r.status_code == 202, r.text
        job = wait_job(env, r.json()["id"])
        assert job["status"] == "completed"
        assert job["row_count"] == 1

        from pathlib import Path

        manifest = json.loads(Path(job["manifest_path"]).read_text(encoding="utf-8"))
        assert manifest["filters"]["judge_source"] == "auto"  # 请求参数留痕
        assert manifest["scoring"]["judge_source"] == "global"  # 解析结果留痕
        assert manifest["scoring"]["judge_model"] == "judge-m"
        assert manifest["scoring"]["self_judging"] is False
        assert manifest["scoring"]["dropped"] == 1
    finally:
        server.shutdown()
        server.server_close()