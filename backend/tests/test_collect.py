"""教师模型收集测试 — 设计书 §8（状态机/并发/重试/限流/停止/恢复/记录 API）。

两类教师端：
- MockTransport（服务级）：精确控制 成功/5xx/401/超时/并发探针。
- 真实本地假服务器（E2E）：验证 httpx 客户端与端点拼装的完整链路。
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from sqlmodel import Session, select

from app.config import config
from app.domain.teacher_clients import is_ollama_native
from app.infra.db import get_engine
from app.models.tables import PromptRecord
from app.services import collect_service
from app.services.collect_service import (
    CollectOptions,
    CollectServiceError,
    recover_interrupted,
    start_collection,
    stop_collection,
)

FAST = CollectOptions(  # 退避为 0，测试不等待
    concurrency=4, qps=0, max_retries=3, timeout_s=10, backoff_base_s=0.0
)


# ── 辅助 ──


def make_project(env, name: str = "p", endpoint: str = "http://teacher.local/v1", model: str = "mock-model") -> int:
    r = env.client.post(
        "/api/projects",
        json={"name": name, "teacher_model": model, "teacher_endpoint": endpoint},
    )
    assert r.status_code == 201, r.text
    return r.json()["project"]["id"]


def add_records(pid: int, prompts: list[str]) -> list[int]:
    ids = []
    with Session(get_engine()) as s:
        from app.domain.dedup import prompt_hash
        from app.models.tables import utcnow

        for p in prompts:
            r = PromptRecord(
                project_id=pid,
                prompt_text=p,
                prompt_hash=prompt_hash(p),
                metadata_json="{}",
                status="pending",
            )
            s.add(r)
            s.commit()
            s.refresh(r)
            ids.append(r.id)
    return ids


def records_state(pid: int) -> dict[int, str]:
    with Session(get_engine()) as s:
        return {
            r.id: r.status
            for r in s.exec(
                select(PromptRecord).where(PromptRecord.project_id == pid)
            ).all()
        }


def records_full(pid: int) -> list[PromptRecord]:
    with Session(get_engine()) as s:
        return list(
            s.exec(
                select(PromptRecord)
                .where(PromptRecord.project_id == pid)
                .order_by(PromptRecord.id)
            ).all()
        )


def wait_inactive(env, pid: int, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = env.client.get(f"/api/projects/{pid}/collect/status")
        assert st.status_code == 200, st.text
        data = st.json()
        if not data["active"]:
            return data
        time.sleep(0.05)
    raise AssertionError(f"收集未在 {timeout}s 内结束")


def ok_response(prompt: str) -> httpx.Response:
    return httpx.Response(
        200, json={"choices": [{"message": {"content": f"教师回答：{prompt}"}}]}
    )


def async_ok(request: httpx.Request) -> object:
    body = json.loads(request.content)
    prompt = body["messages"][-1]["content"]
    return ok_response(prompt)


class _AsyncOK:
    """异步 MockTransport handler（制造真实的并发交错）。"""

    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.running = 0
        self.max_running = 0
        self.count = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.count += 1
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        if self.delay:
            await asyncio.sleep(self.delay)
        self.running -= 1
        body = json.loads(request.content)
        return ok_response(body["messages"][-1]["content"])


def mock_transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


# ── 客户端选择 ──


def test_client_selection() -> None:
    assert is_ollama_native("http://127.0.0.1:11434/api/chat")
    assert is_ollama_native("http://localhost:11434/api/generate")
    assert not is_ollama_native("https://api.openai.com/v1")
    assert not is_ollama_native("http://127.0.0.1:8000/v1/chat/completions")


# ── 基础流程 ──


def test_collect_success_flow(env) -> None:
    pid = make_project(env)
    ids = add_records(pid, ["题一", "题二", "题三"])
    probe = _AsyncOK()
    result = start_collection(pid, FAST, transport=mock_transport(probe))
    assert result["queued"] == 3
    wait_inactive(env, pid)

    state = records_state(pid)
    assert all(state[i] == "completed" for i in ids)
    recs = {r.id: r for r in records_full(pid)}
    assert recs[ids[0]].teacher_response == "教师回答：题一"
    assert recs[ids[0]].error_message is None
    assert recs[ids[0]].attempt_count == 1
    assert probe.count == 3

    # 尝试历史：请求/响应/延迟留痕（设计书 §8.2）
    detail = env.client.get(f"/api/records/{ids[0]}").json()
    att = detail["attempts"][0]
    assert att["status"] == "success"
    assert att["model"] == "mock-model"
    assert att["latency_ms"] >= 0
    assert "题一" in att["response_preview"]
    assert "题一" in detail["record"]["prompt_text"]


def test_collect_requires_teacher_config(env) -> None:
    pid = env.client.post("/api/projects", json={"name": "bare"}).json()["project"]["id"]
    add_records(pid, ["题"])
    res = env.client.post(f"/api/projects/{pid}/collect", json={})
    assert res.status_code == 422
    assert "教师模型" in res.json()["detail"]


def test_collect_no_pending_rejected(env) -> None:
    pid = make_project(env)
    res = env.client.post(f"/api/projects/{pid}/collect", json={})
    assert res.status_code == 409


# ── 重试与退避（设计书 §8.2）──


def test_retry_on_5xx_then_success(env) -> None:
    pid = make_project(env)
    ids = add_records(pid, ["会失败的题"])
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 2:
            return httpx.Response(503, json={"error": "unavailable"})
        body = json.loads(request.content)
        return ok_response(body["messages"][-1]["content"])

    start_collection(pid, FAST, transport=mock_transport(handler))
    wait_inactive(env, pid)

    rec = records_full(pid)[0]
    assert rec.status == "completed"
    assert rec.attempt_count == 3  # 2 次失败 + 1 次成功
    detail = env.client.get(f"/api/records/{ids[0]}").json()
    statuses = [a["status"] for a in detail["attempts"]]
    assert statuses == ["success", "failed", "failed"]  # 倒序（最新在前）


def test_non_retryable_401_fails_fast(env) -> None:
    pid = make_project(env)
    ids = add_records(pid, ["鉴权失败题"])
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, json={"error": "invalid key"})

    start_collection(pid, FAST, transport=mock_transport(handler))
    wait_inactive(env, pid)

    assert calls["n"] == 1  # 401 不重试
    rec = records_full(pid)[0]
    assert rec.status == "failed"
    assert "401" in (rec.error_message or "")
    assert rec.attempt_count == 1


def test_timeout_recorded(env) -> None:
    pid = make_project(env)
    ids = add_records(pid, ["超时题"])

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    opts = CollectOptions(concurrency=1, max_retries=1, backoff_base_s=0.0)
    start_collection(pid, opts, transport=mock_transport(handler))
    wait_inactive(env, pid)

    rec = records_full(pid)[0]
    assert rec.status == "failed"
    assert "超时" in (rec.error_message or "")
    detail = env.client.get(f"/api/records/{ids[0]}").json()
    assert detail["attempts"][0]["status"] == "timeout"


def test_single_record_retry_api(env) -> None:
    """单条重试（设计书 §6.3）：failed → pending → 收集成功。"""
    pid = make_project(env)
    ids = add_records(pid, ["重试题"])
    # 先制造失败（401）
    async def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    start_collection(pid, FAST, transport=mock_transport(bad))
    wait_inactive(env, pid)
    assert records_full(pid)[0].status == "failed"

    # 重试：经服务层注入好端
    async def good(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return ok_response(body["messages"][-1]["content"])

    result = collect_service.retry_record(ids[0], transport=mock_transport(good))
    assert result["queued"] == 1
    wait_inactive(env, pid)
    rec = records_full(pid)[0]
    assert rec.status == "completed"
    assert rec.attempt_count == 2  # 跨重试累计


def test_bulk_retry_failed(env) -> None:
    pid = make_project(env)
    ids = add_records(pid, ["败1", "败2", "成3"])

    calls = {"n": 0}

    async def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads(request.content)
        prompt = body["messages"][-1]["content"]
        if prompt == "成3":
            return ok_response(prompt)
        return httpx.Response(500)

    start_collection(pid, FAST, transport=mock_transport(flaky))
    wait_inactive(env, pid)
    state = records_state(pid)
    assert state[ids[0]] == "failed" and state[ids[2]] == "completed"

    # 批量重试失败项（only_failed）
    async def good(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return ok_response(body["messages"][-1]["content"])

    result = start_collection(
        pid, FAST, only_failed=True, transport=mock_transport(good)
    )
    assert result["queued"] == 2
    wait_inactive(env, pid)
    state = records_state(pid)
    assert all(state[i] == "completed" for i in ids)


# ── 并发与限流（设计书 §8.2）──


def test_concurrency_limit(env) -> None:
    pid = make_project(env)
    ids = add_records(pid, [f"并发题{i}" for i in range(20)])
    probe = _AsyncOK(delay=0.02)
    opts = CollectOptions(concurrency=3, backoff_base_s=0.0)
    start_collection(pid, opts, transport=mock_transport(probe))
    wait_inactive(env, pid)

    assert probe.count == 20
    assert probe.max_running <= 3  # Semaphore 上限生效
    assert probe.max_running >= 2  # 确实并发了
    assert all(records_state(pid)[i] == "completed" for i in ids)


def test_qps_limit(env) -> None:
    pid = make_project(env)
    add_records(pid, [f"限速题{i}" for i in range(6)])
    probe = _AsyncOK(delay=0.0)
    opts = CollectOptions(concurrency=8, qps=25, backoff_base_s=0.0)  # 40ms 间隔
    t0 = time.monotonic()
    start_collection(pid, opts, transport=mock_transport(probe))
    wait_inactive(env, pid)
    elapsed = time.monotonic() - t0
    # 6 条 × 40ms 最小间隔 ≈ 200ms（首条立即）；宽松下界防抖
    assert elapsed >= 0.15, f"QPS 限流未生效（elapsed={elapsed:.3f}s）"


# ── 停止（扩展：长任务可中断）──


def test_stop_collection(env) -> None:
    pid = make_project(env)
    ids = add_records(pid, [f"停止题{i}" for i in range(20)])
    probe = _AsyncOK(delay=0.05)
    opts = CollectOptions(concurrency=1, backoff_base_s=0.0)
    start_collection(pid, opts, transport=mock_transport(probe))
    time.sleep(0.3)
    res = env.client.post(f"/api/projects/{pid}/collect/stop")
    assert res.status_code == 200
    data = wait_inactive(env, pid, timeout=30)

    state = records_state(pid)
    completed = sum(1 for v in state.values() if v == "completed")
    pending = sum(1 for v in state.values() if v == "pending")
    running = sum(1 for v in state.values() if v == "running")
    assert 1 <= completed < 20  # 停止前已完成若干
    assert pending >= 1  # 剩余留在 pending（不丢任务）
    assert running == 0  # 无 running 僵尸


def test_stop_when_inactive_rejected(env) -> None:
    pid = make_project(env)
    res = env.client.post(f"/api/projects/{pid}/collect/stop")
    assert res.status_code == 409


def test_duplicate_start_rejected(env) -> None:
    pid = make_project(env)
    add_records(pid, [f"重复题{i}" for i in range(5)])
    probe = _AsyncOK(delay=0.05)
    opts = CollectOptions(concurrency=1, backoff_base_s=0.0)
    start_collection(pid, opts, transport=mock_transport(probe))
    try:
        # 第二次启动应被拒（同一项目并发保护）
        try:
            start_collection(pid, opts, transport=mock_transport(probe))
            raise AssertionError("重复启动未被拒绝")
        except CollectServiceError as e:
            assert e.status_code == 409
    finally:
        env.client.post(f"/api/projects/{pid}/collect/stop")
        wait_inactive(env, pid, timeout=30)


# ── 单条提示录入（设计书 §1.2）──


def test_single_prompt_record(env) -> None:
    pid = make_project(env)
    r = env.client.post(
        f"/api/projects/{pid}/records",
        json={"prompt": "手工录入的题", "system_prompt": "你是老师"},
    )
    assert r.status_code == 201, r.text
    rec = r.json()["record"]
    assert rec["status"] == "pending"
    assert rec["prompt_text"] == "手工录入的题"
    assert rec["has_system"] is True

    # 重复 → 409
    r2 = env.client.post(f"/api/projects/{pid}/records", json={"prompt": "手工录入的题"})
    assert r2.status_code == 409
    assert "已存在" in r2.json()["detail"]

    # 超长 → 422
    r3 = env.client.post(
        f"/api/projects/{pid}/records", json={"prompt": "长" * (config.max_prompt_chars + 1)}
    )
    assert r3.status_code == 422

    # 录入后可被收集
    probe = _AsyncOK()
    start_collection(pid, FAST, transport=mock_transport(probe))
    wait_inactive(env, pid)
    assert records_full(pid)[0].status == "completed"


# ── 记录查询 API ──


def test_records_list_filters(env) -> None:
    pid = make_project(env)
    ids = add_records(pid, ["alpha 题", "beta 题", "gamma 题"])
    # 手工改状态
    with Session(get_engine()) as s:
        recs = {r.id: r for r in s.exec(select(PromptRecord)).all()}
        recs[ids[0]].status = "completed"
        recs[ids[0]].teacher_response = "回答"
        s.add(recs[ids[0]])
        s.commit()

    all_recs = env.client.get(f"/api/projects/{pid}/records").json()
    assert all_recs["total"] == 3
    assert len(all_recs["records"]) == 3

    done = env.client.get(f"/api/projects/{pid}/records", params={"status": "completed"}).json()
    assert done["total"] == 1
    assert done["records"][0]["id"] == ids[0]
    assert done["records"][0]["response_preview"] == "回答"

    found = env.client.get(f"/api/projects/{pid}/records", params={"q": "beta"}).json()
    assert found["total"] == 1
    assert found["records"][0]["prompt_preview"] == "beta 题"

    # 通配符转义：% 不应匹配全部
    wild = env.client.get(f"/api/projects/{pid}/records", params={"q": "%"}).json()
    assert wild["total"] == 0

    page = env.client.get(
        f"/api/projects/{pid}/records", params={"limit": 2, "offset": 0}
    ).json()
    assert len(page["records"]) == 2
    page2 = env.client.get(
        f"/api/projects/{pid}/records", params={"limit": 2, "offset": 2}
    ).json()
    assert len(page2["records"]) == 1

    # 详情 404
    assert env.client.get("/api/records/999999").status_code == 404


def test_retry_status_guards(env) -> None:
    pid = make_project(env)
    ids = add_records(pid, ["守卫题"])
    # pending 不可重试
    res = env.client.post(f"/api/records/{ids[0]}/retry")
    assert res.status_code == 409
    # 404
    assert env.client.post("/api/records/999999/retry").status_code == 404


# ── 重启恢复（设计书 §8.2）──


def test_recover_interrupted(env) -> None:
    pid1 = make_project(env, name="p1")
    pid2 = make_project(env, name="p2")
    ids1 = add_records(pid1, ["中断1", "中断2"])
    ids2 = add_records(pid2, ["中断3"])
    with Session(get_engine()) as s:
        for rid in ids1 + ids2:
            r = s.get(PromptRecord, rid)
            r.status = "running"
            s.add(r)
        s.commit()

    result = recover_interrupted()
    assert result["reset"] == 3
    assert result["projects"] == {pid1: 2, pid2: 1}
    state = records_state(pid1)
    assert all(state[i] == "pending" for i in ids1)

    # API 暴露恢复信息（lifespan 快照）
    env.app.state.recovery = result
    res = env.client.get("/api/collection/recovery")
    assert res.status_code == 200
    assert res.json()["reset"] == 3


def test_recovery_at_startup(env) -> None:
    """lifespan 启动即恢复：新 app 实例启动前留下的 running 记录被重置。"""
    from fastapi.testclient import TestClient

    from app.api import create_app

    # 旧实例遗留 running 记录
    pid = make_project(env)
    ids = add_records(pid, ["遗留题"])
    with Session(get_engine()) as s:
        r = s.get(PromptRecord, ids[0])
        r.status = "running"
        s.add(r)
        s.commit()

    # 新 app（同数据目录）启动 → lifespan 恢复
    app2 = create_app()
    with TestClient(app2) as client2:
        rec = client2.get("/api/collection/recovery").json()
        assert rec["reset"] >= 1
        assert client2.get(f"/api/projects/{pid}/records").json()["records"][0]["status"] == "pending"


# ── E2E：真实本地假教师服务器（验证 httpx 客户端与端点拼装）──


class _FakeTeacher(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length))
        prompt = body["messages"][-1]["content"]
        payload = json.dumps(
            {"choices": [{"message": {"content": f"教师回答：{prompt}"}}]}
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # 静默
        pass


def test_e2e_real_teacher_server(env) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeTeacher)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        pid = make_project(
            env,
            name="e2e",
            endpoint=f"http://127.0.0.1:{port}/v1",
            model="fake-teacher",
        )
        ids = add_records(pid, ["端到端题一", "端到端题二"])

        res = env.client.post(f"/api/projects/{pid}/collect", json={"concurrency": 2})
        assert res.status_code == 202, res.text
        assert res.json()["queued"] == 2

        data = wait_inactive(env, pid, timeout=30)
        state = records_state(pid)
        assert all(state[i] == "completed" for i in ids)

        recs = {r.id: r for r in records_full(pid)}
        assert recs[ids[0]].teacher_response == "教师回答：端到端题一"

        detail = env.client.get(f"/api/records/{ids[0]}").json()
        assert detail["attempts"][0]["status"] == "success"
        assert detail["attempts"][0]["model"] == "fake-teacher"
    finally:
        server.shutdown()
        server.server_close()


# ── SSE 进度端点 ──


def test_collect_progress_sse(env) -> None:
    pid = make_project(env)
    add_records(pid, ["SSE题"])
    probe = _AsyncOK(delay=0.05)
    start_collection(pid, FAST, transport=mock_transport(probe))
    with env.client.stream(
        "GET", f"/api/projects/{pid}/collect/progress"
    ) as resp:
        assert resp.status_code == 200
        frames = []
        cur_event = ""
        for line in resp.iter_lines():
            if line.startswith("event:"):
                cur_event = line[6:].strip()
            elif line.startswith("data:"):
                d = json.loads(line[5:].strip())
                d.setdefault("type", cur_event)  # snapshot 类型在 event 行
                frames.append(d)
            if any(f.get("type") in ("done", "failed") for f in frames):
                break
    types = [f.get("type") for f in frames]
    assert "snapshot" in types
    assert "done" in types
    done = next(f for f in frames if f.get("type") == "done")
    assert done["success"] == 1