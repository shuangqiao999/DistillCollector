"""审查第 2 轮（S9）修复回归测试。

覆盖子代理独立审查报告的已修复项：
- S1 编码探测 64KB 采样截断误判（严重）
- M1 commit 双重提交 TOCTOU / M2 入库期间回滚竞态 / M5 parsing 批次卡死
- M3 max_retries=0 僵尸记录 / M6 导出未列举异常永久 running
- L2 CSV 物理行号 / L4 无 scheme 端点 / L5 PATCH 空名 / L6 status 404 / L7 孤儿文件
（M4 为线程锁原子性，由代码评审 + 既有串行重复启动测试覆盖；
 L1 SSE missing 挂起为代码路径修复；L3 PII 校验位见 test_export.py。）
"""
from __future__ import annotations

import time

import httpx
import pytest
from sqlmodel import Session, select

from app.config import config
from app.domain.dedup import file_hash
from app.domain.parsers import detect_encoding, iter_rows
from app.domain.teacher_clients import is_ollama_native, normalize_endpoint
from app.infra.db import get_engine
from app.models.tables import ExportJob, ImportBatch, PromptRecord
from app.services import export_service, import_service
from app.services.collect_service import CollectOptions, start_collection
from app.services.import_service import recover_interrupted_batches

FAST = CollectOptions(  # 退避为 0，测试不等待
    concurrency=2, qps=0, max_retries=1, timeout_s=5, backoff_base_s=0.0
)


# ── 辅助（与 test_imports.py / test_collect.py 同构）──


def make_project(env, name: str = "p", **kw) -> int:
    r = env.client.post("/api/projects", json={"name": name, **kw})
    assert r.status_code == 201, r.text
    return r.json()["project"]["id"]


def upload(env, project_id: int, filename: str, content: bytes):
    return env.client.post(
        f"/api/projects/{project_id}/imports",
        params={"filename": filename},
        content=content,
        headers={"Content-Type": "application/octet-stream"},
    )


def wait_batch(env, batch_id: int, statuses: tuple[str, ...], timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last = "?"
    while time.time() < deadline:
        r = env.client.get(f"/api/imports/{batch_id}")
        assert r.status_code == 200, r.text
        last = r.json()["batch"]["status"]
        if last in statuses:
            return r.json()["batch"]
        time.sleep(0.05)
    raise AssertionError(f"批次 {batch_id} 等待 {statuses} 超时，最后状态={last}")


def commit(env, batch_id: int, **kw):
    r = env.client.post(
        f"/api/imports/{batch_id}/commit", json={"mapping": {}, **kw}
    )
    assert r.status_code == 202, r.text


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


# ── S1（严重）：>64KB 无 BOM UTF-8 采样边界截断不得误判 ──


def test_detect_encoding_utf8_boundary_truncation(tmp_path) -> None:
    # 65536 % 3 == 1：纯中文 UTF-8 文件在采样边界必然截断多字节字符
    text = "题" * 30000  # 90000 字节
    p = tmp_path / "big.txt"
    p.write_bytes(text.encode("utf-8"))
    assert p.stat().st_size > 65536
    assert 65536 % 3 != 0  # 前提：边界确实截断
    assert detect_encoding(p) == "utf-8"


def test_detect_encoding_other_encodings_unaffected(tmp_path) -> None:
    p = tmp_path / "gb.txt"
    p.write_bytes(("题目测试中文编码" * 5000).encode("gb18030"))
    assert detect_encoding(p) == "gb18030"


def test_large_utf8_import_content_intact(env) -> None:
    """S1 集成回归：大文件导入后内容逐字正确（乱码即失败）。"""
    pid = make_project(env)
    # 每行内容唯一（避免触发 prompt 级去重）；总量越过 64KB 采样边界
    lines = [f"中文题目内容测试编码与行号第{i}行" for i in range(5000)]
    content = ("\n".join(lines) + "\n").encode("utf-8")
    assert len(content) > 65536
    r = upload(env, pid, "big.txt", content)
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    b = wait_batch(env, bid, ("preview", "failed"))
    assert b["status"] == "preview", b.get("error")
    pv = env.client.get(f"/api/imports/{bid}/preview").json()
    assert pv["encoding"] == "utf-8"

    commit(env, bid)
    b = wait_batch(env, bid, ("committed", "failed"))
    assert b["status"] == "committed", b.get("error")
    with Session(get_engine()) as s:
        recs = s.exec(
            select(PromptRecord).where(PromptRecord.project_id == pid)
        ).all()
    assert len(recs) == 5000
    # 逐字比对：编码误判导致的乱码在此必然暴露
    assert sorted(x.prompt_text for x in recs) == sorted(lines)


# ── M1：commit 双重提交原子拦截 ──


def test_commit_double_submit_rejected(env) -> None:
    pid = make_project(env)
    r = upload(env, pid, "q.txt", "题目一\n题目二\n".encode())
    bid = r.json()["id"]
    wait_batch(env, bid, ("preview",))

    # 模拟「入库任务已占位」（API 层 submit 前 try_begin_commit）
    assert import_service.try_begin_commit(bid) is True
    assert import_service.try_begin_commit(bid) is False  # 原子：二次占位失败
    r2 = env.client.post(f"/api/imports/{bid}/commit", json={"mapping": {}})
    assert r2.status_code == 409
    assert "入库中" in r2.json()["detail"]

    import_service.end_commit(bid)
    commit(env, bid)  # 释放后可正常提交
    b = wait_batch(env, bid, ("committed", "failed"))
    assert b["status"] == "committed", b.get("error")


def test_commit_submit_failure_releases_slot(env, monkeypatch) -> None:
    """入队异常不得留下「幽灵占位」永久锁死批次。"""
    pid = make_project(env)
    r = upload(env, pid, "q.txt", "题目\n".encode())
    bid = r.json()["id"]
    wait_batch(env, bid, ("preview",))

    def _boom(*a, **kw):
        raise RuntimeError("线程池不可用")

    monkeypatch.setattr("app.api.imports.runner.submit", _boom)
    # 未被吞的异常会穿透到 TestClient（raise_server_exceptions 默认 True）
    with pytest.raises(RuntimeError):
        env.client.post(f"/api/imports/{bid}/commit", json={"mapping": {}})
    assert import_service.is_commit_active(bid) is False  # 占位已释放
    assert import_service.try_begin_commit(bid) is True
    import_service.end_commit(bid)


# ── M2：入库进行期间禁止回滚 ──


def test_rollback_during_commit_rejected(env) -> None:
    pid = make_project(env)
    r = upload(env, pid, "q.txt", "题目\n".encode())
    bid = r.json()["id"]
    wait_batch(env, bid, ("preview",))

    assert import_service.try_begin_commit(bid) is True
    r2 = env.client.post(f"/api/imports/{bid}/rollback", json={})
    assert r2.status_code == 409
    assert "入库中" in r2.json()["detail"]

    import_service.end_commit(bid)
    r3 = env.client.post(f"/api/imports/{bid}/rollback", json={})
    assert r3.status_code == 200


# ── M5：parsing 批次启动恢复 + failed 批次放行重导 ──


def test_parsing_batch_recovery_and_reimport(env) -> None:
    pid = make_project(env)
    content = "重新导入的题\n".encode()
    with Session(get_engine()) as s:
        b = ImportBatch(
            project_id=pid,
            source_filename="q.txt",
            source_format="txt",
            file_hash=file_hash(content),
            stored_path="",
            status="parsing",  # 模拟进程中断遗留
        )
        s.add(b)
        s.commit()
        s.refresh(b)
        bid = b.id or 0

    assert recover_interrupted_batches() >= 1
    info = env.client.get(f"/api/imports/{bid}").json()["batch"]
    assert info["status"] == "failed"
    assert "中断" in (info["error"] or "")

    # failed 批次不再阻断同文件重新导入（M5 恢复路径闭环）
    r = upload(env, pid, "q.txt", content)
    assert r.status_code == 201, r.text
    b2 = wait_batch(env, r.json()["id"], ("preview", "failed"))
    assert b2["status"] == "preview"


# ── M3：max_retries=0 至少尝试 1 次，不得卡 running ──


def test_max_retries_zero_attempts_once(env) -> None:
    pid = make_project(
        env, teacher_model="m", teacher_endpoint="http://teacher.local/v1"
    )
    with Session(get_engine()) as s:
        rec = PromptRecord(
            project_id=pid,
            prompt_text="必败题",
            prompt_hash="h0" * 32,
            metadata_json="{}",
            status="pending",
        )
        s.add(rec)
        s.commit()
        s.refresh(rec)
        rid = rec.id or 0

    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500, json={"error": "boom"})

    start_collection(
        pid,
        CollectOptions(
            concurrency=1, qps=0, max_retries=0, timeout_s=5, backoff_base_s=0.0
        ),
        transport=httpx.MockTransport(handler),
    )
    wait_inactive(env, pid)

    with Session(get_engine()) as s:
        r = s.get(PromptRecord, rid)
    assert r is not None
    assert r.status == "failed"  # 不得停留 running
    assert r.attempt_count == 1
    assert calls["n"] == 1


def test_collect_api_rejects_max_retries_zero(env) -> None:
    pid = make_project(env, teacher_model="m", teacher_endpoint="http://t.local/v1")
    r = env.client.post(f"/api/projects/{pid}/collect", json={"max_retries": 0})
    assert r.status_code == 422


# ── M6：导出未列举异常 → job failed（不得永久 running）──


def test_export_unexpected_exception_marks_failed(env, monkeypatch) -> None:
    pid = make_project(env)
    with Session(get_engine()) as s:
        job = ExportJob(
            project_id=pid, output_path="", filter_json="{}", status="running"
        )
        s.add(job)
        s.commit()
        s.refresh(job)
        jid = job.id or 0

    def _boom(project_id, filters, publish=None):  # type: ignore[no-untyped-def]
        raise RuntimeError("模拟数据库 OperationalError")

    monkeypatch.setattr(export_service, "run_gates", _boom)
    events: list[dict] = []
    export_service.run_export(
        jid, pid, export_service.ExportFilters(), publish=events.append
    )

    j = env.client.get(f"/api/exports/{jid}").json()
    assert j["status"] == "failed"
    assert "模拟数据库 OperationalError" in (j["error"] or "")
    assert any(e.get("type") == "failed" for e in events)


# ── L2：CSV 跨行引号字段 → 物理行号 ──


def test_csv_multiline_field_physical_row_numbers(tmp_path) -> None:
    p = tmp_path / "q.csv"
    # 物理行：1 表头 / 2-3 记录一 / 4-5 记录二
    # write_bytes 避免 Windows 文本模式把 \n 转成 \r\n
    p.write_bytes(
        'question,note\n"第一题\n第二行",单行\n"跨行\n字段",尾行\n'.encode("utf-8")
    )
    rows = list(iter_rows(p, "csv", "utf-8"))
    assert [r.row_number for r in rows] == [3, 5]
    assert rows[0].data["question"] == "第一题\n第二行"


# ── L4：无 scheme 端点规范化 ──


def test_normalize_endpoint_without_scheme() -> None:
    assert normalize_endpoint("localhost:11434/api/chat") == "http://localhost:11434/api/chat"
    assert normalize_endpoint("127.0.0.1:11434/api/generate") == "http://127.0.0.1:11434/api/generate"
    assert normalize_endpoint("") == ""
    assert normalize_endpoint("  https://x/v1  ") == "https://x/v1"
    # 规范化后 Ollama 原生协议识别正确（此前 localhost:port 会误判 origin）
    assert is_ollama_native("localhost:11434/api/chat")
    assert is_ollama_native("127.0.0.1:11434/api/generate")


def test_project_endpoints_normalized_on_save(env) -> None:
    pid = make_project(env)
    r = env.client.patch(
        f"/api/projects/{pid}", json={"teacher_endpoint": "localhost:11434/api/chat"}
    )
    assert r.status_code == 200
    assert r.json()["project"]["teacher_endpoint"] == "http://localhost:11434/api/chat"
    r2 = env.client.post(
        "/api/projects",
        json={"name": "p2", "teacher_endpoint": "127.0.0.1:11434/api/chat"},
    )
    assert r2.status_code == 201
    assert (
        r2.json()["project"]["teacher_endpoint"]
        == "http://127.0.0.1:11434/api/chat"
    )


# ── L5：PATCH 名称 strip 后为空 → 422（与 POST 一致）──


def test_patch_blank_name_rejected(env) -> None:
    pid = make_project(env)
    r = env.client.patch(f"/api/projects/{pid}", json={"name": "   "})
    assert r.status_code == 422


# ── L6：collect/status 项目不存在 → 404 ──


def test_collect_status_missing_project_404(env) -> None:
    r = env.client.get("/api/projects/99999/collect/status")
    assert r.status_code == 404


# ── L7：删除项目清理导出目录（目录）与上传目录（含 preview sidecar）──


def test_delete_project_removes_export_and_upload_dirs(env) -> None:
    pid = make_project(env)
    # 上传批次（产生留存文件 + preview sidecar）
    r = upload(env, pid, "q.txt", "题目\n".encode())
    bid = r.json()["id"]
    wait_batch(env, bid, ("preview",))
    # 模拟导出产物目录（output_path 为目录——原 unlink 路径即在此残留）
    ed = config.exports_dir / str(pid) / "export_999"
    ed.mkdir(parents=True, exist_ok=True)
    (ed / "distillation_dataset.jsonl").write_text("{}", encoding="utf-8")
    with Session(get_engine()) as s:
        job = ExportJob(
            project_id=pid,
            output_path=str(ed),
            filter_json="{}",
            status="completed",
            manifest_path=str(ed / "manifest.json"),
        )
        s.add(job)
        s.commit()

    assert (config.uploads_dir / str(pid)).exists()
    r2 = env.client.delete(f"/api/projects/{pid}")
    assert r2.status_code == 200, r2.text
    assert not (config.exports_dir / str(pid)).exists()
    assert not (config.uploads_dir / str(pid)).exists()