"""题集导入测试 — 设计书 §5（解析/映射/预览/入库/去重/回滚/模板）。

后台任务（解析/入库）经线程池执行，测试以轮询等待终态。
"""
from __future__ import annotations

import json
import time

from sqlmodel import Session, select

from app.config import config
from app.infra.db import get_engine
from app.models.tables import ImportBatch, PromptRecord


# ── 辅助 ──


def make_project(env, name: str = "p") -> int:
    r = env.client.post("/api/projects", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["project"]["id"]


def upload(env, project_id: int, filename: str, content: bytes):
    r = env.client.post(
        f"/api/projects/{project_id}/imports",
        params={"filename": filename},
        content=content,
        headers={"Content-Type": "application/octet-stream"},
    )
    return r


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


def commit(env, batch_id: int, mapping: dict | None = None, **kw):
    r = env.client.post(
        f"/api/imports/{batch_id}/commit",
        json={"mapping": mapping or {}, **kw},
    )
    assert r.status_code == 202, r.text
    return r.json()


def records_of(env, project_id: int) -> list[PromptRecord]:
    with Session(get_engine()) as s:
        return list(
            s.exec(
                select(PromptRecord)
                .where(PromptRecord.project_id == project_id)
                .order_by(PromptRecord.id)
            ).all()
        )


# ── 基础流程 ──


def test_txt_import_flow(env) -> None:
    pid = make_project(env)
    r = upload(env, pid, "q.txt", "第一题\n第二题\n\n第三题\n".encode())
    assert r.status_code == 201, r.text
    batch_id = r.json()["id"]

    b = wait_batch(env, batch_id, ("preview", "failed"))
    assert b["status"] == "preview", b.get("error")
    assert b["total_rows"] == 4

    pv = env.client.get(f"/api/imports/{batch_id}/preview").json()
    assert pv["total_rows"] == 4
    assert pv["empty_rows"] == 1
    assert len(pv["samples"]) == 3

    commit(env, batch_id)  # txt 无需映射
    b = wait_batch(env, batch_id, ("committed", "failed"))
    assert b["status"] == "committed", b.get("error")
    assert (b["success_rows"], b["skipped_rows"], b["failed_rows"]) == (3, 1, 0)

    recs = records_of(env, pid)
    assert [x.prompt_text for x in recs] == ["第一题", "第二题", "第三题"]
    assert all(x.status == "pending" for x in recs)
    assert all(x.batch_id == batch_id for x in recs)
    assert all(x.source_file == "q.txt" for x in recs)
    assert all(x.source_row for x in recs)


def test_csv_mapping_preview_and_commit(env) -> None:
    pid = make_project(env)
    csv_bytes = "question,system,difficulty\nq1,s1,难\nq2,,简\n".encode("utf-8")
    r = upload(env, pid, "q.csv", csv_bytes)
    batch_id = r.json()["id"]

    b = wait_batch(env, batch_id, ("preview", "failed"))
    pv = env.client.get(f"/api/imports/{batch_id}/preview").json()
    assert pv["columns"] == ["question", "system", "difficulty"]
    assert pv["encoding"] in ("utf-8", "utf-8-sig")
    assert len(pv["samples"]) == 2
    assert pv["samples"][0]["row"] == 2  # csv 表头为第 1 行

    commit(
        env,
        batch_id,
        {"prompt": "question", "system_prompt": "system", "metadata": ["difficulty"]},
    )
    b = wait_batch(env, batch_id, ("committed", "failed"))
    assert b["status"] == "committed", b.get("error")
    assert (b["success_rows"], b["failed_rows"]) == (2, 0)

    recs = records_of(env, pid)
    assert recs[0].prompt_text == "q1"
    assert recs[0].system_prompt == "s1"
    assert json.loads(recs[0].metadata_json)["difficulty"] == "难"
    assert recs[1].system_prompt is None
    assert json.loads(recs[1].metadata_json)["difficulty"] == "简"


def test_mapping_missing_column_rejected(env) -> None:
    pid = make_project(env)
    r = upload(env, pid, "q.csv", "question\nhello\n".encode())
    batch_id = r.json()["id"]
    wait_batch(env, batch_id, ("preview",))

    res = env.client.post(
        f"/api/imports/{batch_id}/commit", json={"mapping": {"prompt": "不存在"}}
    )
    assert res.status_code == 422
    assert "不存在" in res.json()["detail"]
    # 批次保持 preview，未入库
    assert env.client.get(f"/api/imports/{batch_id}").json()["batch"]["status"] == "preview"
    assert records_of(env, pid) == []


def test_jsonl_bad_row_and_error_report(env) -> None:
    pid = make_project(env)
    content = b'{"question": "a"}\nnot-json\n{"question": "b"}\n'
    r = upload(env, pid, "q.jsonl", content)
    batch_id = r.json()["id"]
    wait_batch(env, batch_id, ("preview",))
    pv = env.client.get(f"/api/imports/{batch_id}/preview").json()
    assert pv["bad_rows"] == 1

    commit(env, batch_id, {"prompt": "question"})
    b = wait_batch(env, batch_id, ("committed", "failed"))
    assert b["status"] == "committed"
    assert (b["success_rows"], b["failed_rows"]) == (2, 1)

    assert b["has_error_report"] is True
    res = env.client.get(f"/api/imports/{batch_id}/errors")
    assert res.status_code == 200
    assert "attachment" in res.headers.get("Content-Disposition", "")
    body = res.text
    assert "invalid_json" in body
    assert "row_number" in body


def test_json_array_and_data_wrapper(env) -> None:
    pid = make_project(env)
    r1 = upload(env, pid, "a.json", b'[{"question": "x"}, {"question": "y"}]')
    b1 = r1.json()["id"]
    wait_batch(env, b1, ("preview",))
    commit(env, b1, {"prompt": "question"})
    assert wait_batch(env, b1, ("committed",))["success_rows"] == 2

    r2 = upload(env, pid, "b.json", b'{"data": [{"question": "z"}]}')
    b2 = r2.json()["id"]
    wait_batch(env, b2, ("preview",))
    commit(env, b2, {"prompt": "question"})
    assert wait_batch(env, b2, ("committed",))["success_rows"] == 1

    assert len(records_of(env, pid)) == 3


def test_json_invalid_structure_rejected(env) -> None:
    pid = make_project(env)
    r = upload(env, pid, "bad.json", b'{"foo": 1}')
    batch_id = r.json()["id"]
    b = wait_batch(env, batch_id, ("failed",))
    assert b["status"] == "failed"
    assert b["error"] and "data" in b["error"]


# ── 校验与错误策略 ──


def test_empty_skipped_and_too_long_failed(env) -> None:
    pid = make_project(env)
    content = ("正常题\n   \n" + "超长" * 20 + "\n").encode()
    r = upload(env, pid, "q.txt", content)
    batch_id = r.json()["id"]
    wait_batch(env, batch_id, ("preview",))

    commit(env, batch_id, max_prompt_chars=10)
    b = wait_batch(env, batch_id, ("committed", "failed"))
    assert b["status"] == "committed"
    assert (b["success_rows"], b["skipped_rows"], b["failed_rows"]) == (1, 1, 1)
    err = env.client.get(f"/api/imports/{batch_id}/errors").text
    assert "prompt_too_long" in err


def test_fail_fast_rolls_back_everything(env) -> None:
    pid = make_project(env)
    content = ("好题1\n坏\n" + "超长" * 20 + "\n好题2\n").encode()
    r = upload(env, pid, "q.txt", content)
    batch_id = r.json()["id"]
    wait_batch(env, batch_id, ("preview",))

    commit(env, batch_id, max_prompt_chars=10, error_policy="fail_fast")
    b = wait_batch(env, batch_id, ("failed",), timeout=30)
    assert b["status"] == "failed"
    assert "回滚" in (b["error"] or "") or b["failed_rows"] > 0
    # fail_fast：整批不留半批数据
    assert records_of(env, pid) == []


# ── 去重（设计书 §4.3）──


def test_file_level_dedup(env) -> None:
    pid = make_project(env)
    content = "同一文件\n".encode()
    assert upload(env, pid, "q.txt", content).status_code == 201
    r2 = upload(env, pid, "副本.txt", content)
    assert r2.status_code == 409
    assert "已导入" in r2.json()["detail"]


def test_dedup_skip_policy(env) -> None:
    pid = make_project(env)
    r1 = upload(env, pid, "b1.txt", "重复题\n新题1\n".encode())
    b1 = r1.json()["id"]
    wait_batch(env, b1, ("preview",))
    commit(env, b1)
    wait_batch(env, b1, ("committed",))

    r2 = upload(env, pid, "b2.txt", "重复题\n新题2\n".encode())
    b2 = r2.json()["id"]
    wait_batch(env, b2, ("preview",))
    commit(env, b2, dedup_policy="skip")
    b = wait_batch(env, b2, ("committed",))
    assert (b["success_rows"], b["skipped_rows"]) == (1, 1)
    assert len(records_of(env, pid)) == 3


def test_dedup_overwrite_and_mark(env) -> None:
    pid = make_project(env)
    # 首批：q1 带 system=s1
    r1 = upload(env, pid, "b1.csv", "question,system\nq1,s1\n".encode())
    b1 = r1.json()["id"]
    wait_batch(env, b1, ("preview",))
    commit(env, b1, {"prompt": "question", "system_prompt": "system"})
    wait_batch(env, b1, ("committed",))

    # 二批：同 prompt 不同 system → overwrite 应更新
    r2 = upload(env, pid, "b2.csv", "question,system\nq1,s2\n".encode())
    b2 = r2.json()["id"]
    wait_batch(env, b2, ("preview",))
    commit(env, b2, {"prompt": "question", "system_prompt": "system"}, dedup_policy="overwrite")
    b = wait_batch(env, b2, ("committed",))
    assert b["success_rows"] == 1
    recs = records_of(env, pid)
    assert len(recs) == 1
    assert recs[0].system_prompt == "s2"

    # 三批：mark 策略 → 保留并标记 _dup_count
    r3 = upload(env, pid, "b3.csv", "question,system\nq1,s3\n".encode())
    b3 = r3.json()["id"]
    wait_batch(env, b3, ("preview",))
    commit(env, b3, {"prompt": "question", "system_prompt": "system"}, dedup_policy="mark")
    b = wait_batch(env, b3, ("committed",))
    assert b["skipped_rows"] == 1
    recs = records_of(env, pid)
    assert len(recs) == 1
    meta = json.loads(recs[0].metadata_json)
    assert meta.get("_dup_count") == 1


def test_overwrite_keeps_collected_response(env) -> None:
    """已有收集响应的记录：overwrite 降级为标记（防止响应失配）。"""
    pid = make_project(env)
    # 用 csv 且两批内容不同（避免文件级去重 409），prompt 相同触发记录级去重
    r1 = upload(env, pid, "b1.csv", "question,system\nq1,s1\n".encode())
    b1 = r1.json()["id"]
    wait_batch(env, b1, ("preview",))
    commit(env, b1, {"prompt": "question", "system_prompt": "system"})
    wait_batch(env, b1, ("committed",))
    with Session(get_engine()) as s:
        rec = s.exec(select(PromptRecord)).one()
        rec.status = "completed"
        rec.teacher_response = "教师响应"
        s.add(rec)
        s.commit()

    r2 = upload(env, pid, "b2.csv", "question,system\nq1,s2\n".encode())
    assert r2.status_code == 201, r2.text
    b2 = r2.json()["id"]
    wait_batch(env, b2, ("preview",))
    commit(env, b2, {"prompt": "question", "system_prompt": "system"}, dedup_policy="overwrite")
    b = wait_batch(env, b2, ("committed",))
    assert b["success_rows"] == 0
    assert b["skipped_rows"] == 1
    with Session(get_engine()) as s:
        rec = s.exec(select(PromptRecord)).one()
        assert rec.teacher_response == "教师响应"
        assert rec.system_prompt == "s1"  # 未被覆盖


# ── 回滚（设计书 §5.6）──


def test_rollback_default_keeps_completed(env) -> None:
    pid = make_project(env)
    r = upload(env, pid, "q.txt", "题1\n题2\n题3\n".encode())
    batch_id = r.json()["id"]
    wait_batch(env, batch_id, ("preview",))
    commit(env, batch_id)
    wait_batch(env, batch_id, ("committed",))

    with Session(get_engine()) as s:
        recs = s.exec(select(PromptRecord)).all()
        recs[0].status = "completed"
        recs[0].teacher_response = "resp"
        s.add(recs[0])
        s.commit()

    res = env.client.post(f"/api/imports/{batch_id}/rollback", json={"force": False})
    assert res.status_code == 200
    assert res.json()["deleted_records"] == 2
    assert env.client.get(f"/api/imports/{batch_id}").json()["batch"]["status"] == "rolled_back"
    left = records_of(env, pid)
    assert len(left) == 1
    assert left[0].status == "completed"


def test_rollback_force_deletes_all(env) -> None:
    pid = make_project(env)
    r = upload(env, pid, "q.txt", "题1\n题2\n".encode())
    batch_id = r.json()["id"]
    wait_batch(env, batch_id, ("preview",))
    commit(env, batch_id)
    wait_batch(env, batch_id, ("committed",))
    with Session(get_engine()) as s:
        recs = s.exec(select(PromptRecord)).all()
        recs[0].status = "completed"
        recs[0].teacher_response = "resp"
        s.add(recs[0])
        s.commit()

    res = env.client.post(f"/api/imports/{batch_id}/rollback", json={"force": True})
    assert res.status_code == 200
    assert res.json()["deleted_records"] == 2
    assert records_of(env, pid) == []


def test_rollback_twice_rejected(env) -> None:
    pid = make_project(env)
    r = upload(env, pid, "q.txt", "题1\n".encode())
    batch_id = r.json()["id"]
    wait_batch(env, batch_id, ("preview",))
    commit(env, batch_id)
    wait_batch(env, batch_id, ("committed",))
    assert env.client.post(f"/api/imports/{batch_id}/rollback", json={}).status_code == 200
    assert env.client.post(f"/api/imports/{batch_id}/rollback", json={}).status_code == 409


# ── 上限与编码 ──


def test_max_rows_limit(env, monkeypatch) -> None:
    monkeypatch.setattr(config, "max_rows", 5)
    pid = make_project(env)
    r = upload(env, pid, "q.txt", ("\n".join(f"题{i}" for i in range(10))).encode())
    batch_id = r.json()["id"]
    b = wait_batch(env, batch_id, ("failed",))
    assert b["status"] == "failed"
    assert "上限" in (b["error"] or "")


def test_max_file_size_limit(env, monkeypatch) -> None:
    monkeypatch.setattr(config, "max_file_mb", 0)  # 0MB → 任何文件都超限
    pid = make_project(env)
    r = upload(env, pid, "q.txt", b"hello")
    assert r.status_code == 413


def test_unsupported_format_rejected(env) -> None:
    pid = make_project(env)
    r = upload(env, pid, "q.xlsx", b"whatever")
    assert r.status_code == 422


def test_gbk_encoding_detected(env) -> None:
    pid = make_project(env)
    lines = ["题目,答案"] + [f"第{i}题勾股定理证明,思路{i}" for i in range(60)]
    content = "\n".join(lines).encode("gbk")
    r = upload(env, pid, "gbk.csv", content)
    batch_id = r.json()["id"]
    b = wait_batch(env, batch_id, ("preview", "failed"))
    assert b["status"] == "preview", b.get("error")
    assert b["encoding"] in ("gbk", "gb2312", "gb18030"), b["encoding"]

    commit(env, batch_id, {"prompt": "题目", "metadata": ["答案"]})
    b = wait_batch(env, batch_id, ("committed", "failed"))
    assert b["status"] == "committed", b.get("error")
    recs = records_of(env, pid)
    assert recs[0].prompt_text == "第0题勾股定理证明"


# ── 大文件流式（设计书 §1.3：10 万行级不爆内存；测试用 1 万行验证事务节奏）──


def test_large_import_10k_rows(env) -> None:
    pid = make_project(env)
    content = ("\n".join(f"问题编号{i}：请简述勾股定理" for i in range(10_000))).encode()
    r = upload(env, pid, "big.txt", content)
    batch_id = r.json()["id"]
    b = wait_batch(env, batch_id, ("preview",), timeout=60)
    assert b["total_rows"] == 10_000
    commit(env, batch_id)
    b = wait_batch(env, batch_id, ("committed",), timeout=120)
    assert b["success_rows"] == 10_000
    assert len(records_of(env, pid)) == 10_000


# ── 模板与批次列表 ──


def test_templates(env) -> None:
    for fmt in ("csv", "txt", "jsonl"):
        res = env.client.get(f"/api/templates/{fmt}")
        assert res.status_code == 200
        assert "attachment" in res.headers.get("Content-Disposition", "")
        assert res.text
    assert env.client.get("/api/templates/exe").status_code == 404


def test_batch_list(env) -> None:
    pid = make_project(env)
    upload(env, pid, "a.txt", "题1\n".encode())
    upload(env, pid, "b.txt", "题2\n".encode())
    res = env.client.get(f"/api/projects/{pid}/imports")
    assert res.status_code == 200
    batches = res.json()["batches"]
    assert len(batches) == 2
    assert {b["source_filename"] for b in batches} == {"a.txt", "b.txt"}