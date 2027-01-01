"""AI 出题生成测试 — 解析容错/计划归一化/生成+去重/自动入库/取消/护栏/API E2E。

教师端用 MockTransport（服务级）与本地假服务器（API E2E）两种形态，
与 test_quality_judge.py 同构。
"""
from __future__ import annotations

import csv
import itertools
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from sqlmodel import Session, select

from app.domain.dedup import prompt_hash
from app.domain.question_gen import (
    allocate_counts,
    normalize_difficulty,
    parse_plan,
    parse_questions,
)
from app.infra.db import get_engine
from app.models.tables import PromptRecord, QgenJob
from app.services import qgen_service
from app.services.qgen_service import QgenServiceError

ENDPOINT = "http://teacher.local/v1"
MODEL = "mock-model"

_BATCH_N_RE = re.compile(r"出 (\d+) 道题")


# ── 辅助 ──


def make_project(env, name: str = "p", with_teacher: bool = True) -> int:
    r = env.client.post(
        "/api/projects",
        json={
            "name": name,
            "teacher_model": MODEL if with_teacher else "",
            "teacher_endpoint": ENDPOINT if with_teacher else "",
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["project"]["id"]


def gen_questions(n: int, call_id: int) -> str:
    """生成 n 道全局唯一的题目（JSON 数组文本）。"""
    items = [
        {
            "question": f"计算题#{call_id}-{i}：已知 f(x)=x+{i}，求 f({i})",
            "difficulty": ["易", "中", "难"][i % 3],
            "topic": f"知识点{i % 2}",
        }
        for i in range(n)
    ]
    return json.dumps(items, ensure_ascii=False)


def qgen_transport(
    calls: list | None = None, garbage_first: bool = False
) -> httpx.MockTransport:
    """按 prompt 中「出 N 道题」返回 N 道唯一题目的 Mock 教师。"""
    counter = itertools.count(1)
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        with lock:
            n_call = next(counter)
        body = json.loads(request.content)
        prompt = body["messages"][-1]["content"]
        m = _BATCH_N_RE.search(prompt)
        n = int(m.group(1)) if m else 20
        if garbage_first and n_call == 1:
            content = "抱歉，我无法完成这个请求。"
        else:
            content = gen_questions(n, n_call)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}]},
        )

    return httpx.MockTransport(handler)


def plan_transport(plan_text: str | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        content = plan_text if plan_text is not None else json.dumps(
            {
                "total": 100,
                "subject": "高中数学",
                "style": "解答题",
                "extra": "",
                "topics": [{"name": "函数", "count": 60}, {"name": "导数", "count": 40}],
                "difficulty": {"易": 30, "中": 50, "难": 20},
            },
            ensure_ascii=False,
        )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )

    return httpx.MockTransport(handler)


def job_of(job_id: int) -> QgenJob | None:
    with Session(get_engine()) as s:
        return s.get(QgenJob, job_id)


def records_of_batch(batch_id: int) -> list[PromptRecord]:
    with Session(get_engine()) as s:
        return list(
            s.exec(
                select(PromptRecord).where(PromptRecord.batch_id == batch_id)
            ).all()
        )


def wait_job(job_id: int, timeout: float = 30.0) -> dict:
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        j = qgen_service.get_qgen(job_id)
        if j["status"] != "running":
            return j
        time.sleep(0.1)
    raise AssertionError(f"任务 {job_id} 超时未结束")


# ── 单元：解析容错 ──


def test_parse_plan_variants() -> None:
    # 裸 JSON（嵌套 topics/difficulty——平衡扫描必须处理嵌套括号）
    p = parse_plan('{"total": 10, "topics": [{"name": "函数", "count": 10}], "difficulty": {"易": 1}}')
    assert p and p["total"] == 10 and p["topics"][0]["name"] == "函数"
    # 代码围栏 + 前后杂讯
    p = parse_plan('好的，计划如下：\n```json\n{"total": 50, "subject": "物理"}\n```\n希望满意！')
    assert p and p["total"] == 50 and p["subject"] == "物理"
    # 字符串内含花括号的题目不干扰扫描
    p = parse_plan('{"total": 3, "extra": "格式 {如题} 注意"}')
    assert p and p["extra"] == "格式 {如题} 注意"
    # 无法解析
    assert parse_plan("我无法输出 JSON") is None
    assert parse_plan("") is None


def test_parse_questions_variants() -> None:
    qs = parse_questions('[{"question": "题1", "difficulty": "易", "topic": "代数"}]')
    assert qs and qs[0]["question"] == "题1" and qs[0]["difficulty"] == "易"
    # 围栏 + 杂讯 + 缺失字段兜底 + 空题跳过
    qs = parse_questions(
        '```json\n[{"question": "题A"}, {"question": "  ", "difficulty": "易"}, '
        '{"question": "题B", "difficulty": "困难"}]\n```'
    )
    assert qs and len(qs) == 2
    assert qs[0]["difficulty"] == "中"  # 缺失 → 中
    assert qs[1]["difficulty"] == "难"  # 困难 → 难
    assert parse_questions("这不是数组") is None


def test_normalize_difficulty() -> None:
    assert normalize_difficulty("简单") == "易"
    assert normalize_difficulty("easy") == "易"
    assert normalize_difficulty("困难") == "难"
    assert normalize_difficulty("hard") == "难"
    assert normalize_difficulty("中等") == "中"
    assert normalize_difficulty("") == "中"


def test_allocate_counts_exact_sum() -> None:
    out = allocate_counts(20, {"易": 30, "中": 50, "难": 20})
    assert sum(out.values()) == 20 and out == {"易": 6, "中": 10, "难": 4}
    out = allocate_counts(7, {"易": 1, "中": 1, "难": 1})
    assert sum(out.values()) == 7
    out = allocate_counts(10, {"a": 0, "b": 0})  # 全零权重 → 均分
    assert sum(out.values()) == 10


def test_normalize_plan_defaults_and_guards() -> None:
    p = qgen_service.normalize_plan({})
    assert p["total"] == 50  # 缺失回退默认
    assert p["subject"] == "综合"
    assert p["difficulty"] == {"易": 30, "中": 50, "难": 20}
    # 同名知识点合并
    p = qgen_service.normalize_plan(
        {"total": 10, "topics": [{"name": "函数", "count": 4}, {"name": "函数", "count": 6}]}
    )
    assert p["topics"] == [{"name": "函数", "count": 10}]
    # 超上限拒绝
    with pytest.raises(QgenServiceError) as ei:
        qgen_service.normalize_plan({"total": 6000})
    assert ei.value.status_code == 422 and "5000" in ei.value.detail


# ── 服务级：需求解析 ──


def test_parse_request_success(env) -> None:
    pid = make_project(env)
    plan = qgen_service.parse_request(
        pid, "帮我生成 100 道高中数学解答题", transport=plan_transport()
    )
    assert plan["total"] == 100
    assert plan["subject"] == "高中数学"
    assert len(plan["topics"]) == 2


def test_parse_request_unparseable(env) -> None:
    pid = make_project(env)
    with pytest.raises(QgenServiceError) as ei:
        qgen_service.parse_request(pid, "出题", transport=plan_transport("我无法解析"))
    assert ei.value.status_code == 502


def test_parse_request_requires_teacher(env) -> None:
    pid = make_project(env, with_teacher=False)
    with pytest.raises(QgenServiceError) as ei:
        qgen_service.parse_request(pid, "生成 10 道题")
    assert ei.value.status_code == 422 and "教师模型" in ei.value.detail


# ── 服务级：生成 + 自动入库 ──


def _make_job(pid: int, plan: dict, total: int | None = None) -> int:
    """手动建 running 任务（绕开 runner，直接测 run_qgen 执行体）。"""
    with Session(get_engine()) as s:
        j = QgenJob(
            project_id=pid,
            request_text="测试需求",
            plan_json=json.dumps(plan, ensure_ascii=False),
            status="running",
            total_planned=total if total is not None else plan["total"],
            model=MODEL,
        )
        s.add(j)
        s.commit()
        s.refresh(j)
        return j.id or 0


def test_run_qgen_full(env) -> None:
    """直接调用 run_qgen（MockTransport 注入）：生成+去重+CSV+自动入库全链路。"""
    pid = make_project(env)
    dup_text = "计算题#1-0：已知 f(x)=x+0，求 f(0)"
    with Session(get_engine()) as s:
        s.add(
            PromptRecord(
                project_id=pid,
                prompt_text=dup_text,
                prompt_hash=prompt_hash(dup_text),
                status="pending",
            )
        )
        s.commit()

    plan = qgen_service.normalize_plan({"total": 5, "subject": "数学"})
    jid = _make_job(pid, plan)

    events: list[dict] = []
    qgen_service.run_qgen(
        jid,
        auto_import=True,
        concurrency=1,
        publish=events.append,
        transport=qgen_transport(),
    )
    job = qgen_service.get_qgen(jid)
    assert job["status"] == "completed", job
    assert job["generated"] == 4  # 5 题生成，1 题与预置记录重复
    assert job["dup_dropped"] == 1
    assert job["failed_batches"] == 0
    assert job["batch_id"]  # 自动入库成功

    # CSV 产物
    from pathlib import Path

    csv_path = Path(job_of(jid).csv_path)
    assert csv_path.is_file()
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["question", "difficulty", "topic"]
    assert len(rows) == 5  # 表头 + 4 行

    # 入库记录：metadata 带 difficulty/topic
    recs = records_of_batch(job["batch_id"])
    assert len(recs) == 4
    metas = [json.loads(r.metadata_json or "{}") for r in recs]
    assert all("difficulty" in m and "topic" in m for m in metas)
    # 进度事件：generate 阶段 + import 阶段 + done
    phases = {e.get("phase") for e in events if e.get("type") == "progress"}
    assert "generate" in phases and "import" in phases
    assert any(e.get("type") == "done" and e.get("batch_id") for e in events)


def test_run_qgen_no_auto_import(env) -> None:
    pid = make_project(env)
    plan = qgen_service.normalize_plan({"total": 3})
    jid = _make_job(pid, plan)

    qgen_service.run_qgen(
        jid, auto_import=False, concurrency=1, transport=qgen_transport()
    )
    job = qgen_service.get_qgen(jid)
    assert job["status"] == "completed"
    assert job["generated"] == 3
    assert job["batch_id"] is None
    assert job["has_csv"] is True


def test_run_qgen_partial_batch_failure(env) -> None:
    """首批解析失败不中断：次批成功 → completed + failed_batches=1。"""
    pid = make_project(env)
    plan = qgen_service.normalize_plan({"total": 25})  # 2 批（20+5）
    jid = _make_job(pid, plan)

    qgen_service.run_qgen(
        jid,
        auto_import=False,
        concurrency=1,
        transport=qgen_transport(garbage_first=True),
    )
    job = qgen_service.get_qgen(jid)
    assert job["status"] == "completed", job
    assert job["failed_batches"] == 1
    assert job["generated"] == 5  # 仅第二批（5 题）成功


def test_run_qgen_all_batches_fail(env) -> None:
    pid = make_project(env)
    plan = qgen_service.normalize_plan({"total": 5})
    jid = _make_job(pid, plan)

    qgen_service.run_qgen(
        jid,
        auto_import=True,
        concurrency=1,
        transport=qgen_transport(garbage_first=True),
    )
    job = qgen_service.get_qgen(jid)
    assert job["status"] == "failed"
    assert job["generated"] == 0
    assert "没有成功生成" in (job["error"] or "")
    assert job["batch_id"] is None  # 失败不触发入库


# ── 并发护栏与取消 ──


def test_create_qgen_concurrent_guard(env) -> None:
    pid = make_project(env)
    with Session(get_engine()) as s:
        s.add(
            QgenJob(
                project_id=pid,
                plan_json="{}",
                status="running",
                total_planned=10,
                model=MODEL,
            )
        )
        s.commit()
    with pytest.raises(QgenServiceError) as ei:
        qgen_service.create_qgen(pid, "出题", {"total": 10})
    assert ei.value.status_code == 409


def test_cancel_qgen_states(env) -> None:
    pid = make_project(env)
    with Session(get_engine()) as s:
        j = QgenJob(
            project_id=pid, plan_json="{}", status="running", total_planned=1, model=MODEL
        )
        s.add(j)
        s.commit()
        s.refresh(j)
        jid = j.id or 0
    r = qgen_service.cancel_qgen(jid)
    assert r["status"] == "cancelled"
    assert job_of(jid).status == "cancelled"
    with pytest.raises(QgenServiceError) as ei:
        qgen_service.cancel_qgen(jid)  # 已取消 → 409
    assert ei.value.status_code == 409


# ── API E2E（本地假服务器，走完整 runner 链路）──


class FakeQgenServer(BaseHTTPRequestHandler):
    """假教师：出题 prompt → 唯一题目数组；解析 prompt → 计划 JSON（带围栏）。"""

    counter = itertools.count(1)
    lock = threading.Lock()

    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        prompt = body["messages"][-1]["content"]
        if "出题需求" in prompt:  # 阶段一：需求解析
            content = "```json\n" + json.dumps(
                {
                    "total": 6,
                    "subject": "初中数学",
                    "style": "填空题",
                    "extra": "",
                    "topics": [{"name": "方程", "count": 6}],
                    "difficulty": {"易": 50, "中": 30, "难": 20},
                },
                ensure_ascii=False,
            ) + "\n```"
        else:  # 阶段二：分批出题
            with FakeQgenServer.lock:
                n_call = next(FakeQgenServer.counter)
            m = _BATCH_N_RE.search(prompt)
            n = int(m.group(1)) if m else 20
            content = gen_questions(n, n_call)
        raw = json.dumps(
            {
                "choices": [
                    {"message": {"content": content}, "finish_reason": "stop"}
                ]
            },
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture()
def fake_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeQgenServer)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    server.shutdown()


def test_qgen_api_full_flow(env, fake_server) -> None:
    r = env.client.post(
        "/api/projects",
        json={"name": "qgen-p", "teacher_model": MODEL, "teacher_endpoint": fake_server},
    )
    assert r.status_code == 201
    pid = r.json()["project"]["id"]

    # 阶段一：需求解析（围栏 JSON 容错）
    r = env.client.post(
        f"/api/projects/{pid}/qgen/parse",
        json={"request_text": "帮我出 6 道初中数学填空题"},
    )
    assert r.status_code == 200, r.text
    plan = r.json()["plan"]
    assert plan["total"] == 6 and plan["subject"] == "初中数学"

    # 阶段二：创建任务（auto_import）
    r = env.client.post(
        f"/api/projects/{pid}/qgen",
        json={"request_text": "帮我出 6 道初中数学填空题", "plan": plan, "auto_import": True},
    )
    assert r.status_code == 202, r.text
    jid = r.json()["id"]

    job = wait_job(jid, timeout=60)
    assert job["status"] == "completed", job
    assert job["generated"] == 6
    assert job["batch_id"]  # 自动入库

    # 入库记录存在且带 metadata
    recs = records_of_batch(job["batch_id"])
    assert len(recs) == 6
    assert json.loads(recs[0].metadata_json or "{}").get("difficulty") in ("易", "中", "难")

    # CSV 下载
    r = env.client.get(f"/api/qgen/{jid}/files/questions.csv")
    assert r.status_code == 200
    assert r.content.decode("utf-8-sig").startswith("question,difficulty,topic")

    # 任务列表 + 状态
    r = env.client.get(f"/api/projects/{pid}/qgen")
    assert r.status_code == 200 and len(r.json()["jobs"]) == 1
    r = env.client.get(f"/api/qgen/{jid}")
    assert r.status_code == 200 and r.json()["status"] == "completed"
    # 原始需求留痕
    assert "初中数学" in r.json()["request_text"]


def test_qgen_api_validation(env, fake_server) -> None:
    pid = make_project(env)
    # 项目无教师模型 → 422
    pid2 = make_project(env, name="no-teacher", with_teacher=False)
    r = env.client.post(
        f"/api/projects/{pid2}/qgen",
        json={"plan": {"total": 10}},
    )
    assert r.status_code == 422 and "教师模型" in r.json()["detail"]
    # 超上限 → 422
    r = env.client.post(
        f"/api/projects/{pid}/qgen",
        json={"plan": {"total": 6000}},
    )
    assert r.status_code == 422 and "5000" in r.json()["detail"]
    # 需求过短 → 422
    r = env.client.post(
        f"/api/projects/{pid}/qgen/parse",
        json={"request_text": "x"},
    )
    assert r.status_code == 422
    # 不存在的任务
    r = env.client.get("/api/qgen/999999")
    assert r.status_code == 404
