"""导出与质量门禁测试 — 设计书 §9（门禁/messages JSONL/manifest/划分/下载）+ PII §10。"""
from __future__ import annotations

import json
import time
from pathlib import Path

from sqlmodel import Session, select

from app.domain.dedup import prompt_hash
from app.domain.pii import scan_and_filter
from app.infra.db import get_engine
from app.models.tables import PromptRecord

# ── 辅助 ──


def make_project(env, name: str = "p") -> int:
    r = env.client.post("/api/projects", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["project"]["id"]


def add_completed(
    pid: int,
    items: list[tuple[str, str | None, str | None, dict | None]],
) -> list[int]:
    """(prompt, response, system_prompt, metadata) → completed 记录。"""
    ids = []
    with Session(get_engine()) as s:
        for prompt, resp, sysp, meta in items:
            r = PromptRecord(
                project_id=pid,
                prompt_text=prompt,
                prompt_hash=prompt_hash(prompt),
                teacher_response=resp,
                system_prompt=sysp,
                metadata_json=json.dumps(meta or {}, ensure_ascii=False),
                status="completed",
            )
            s.add(r)
            s.commit()
            s.refresh(r)
            ids.append(r.id)
    return ids


def wait_export(env, job_id: int, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        d = env.client.get(f"/api/exports/{job_id}")
        assert d.status_code == 200, d.text
        data = d.json()
        if data["status"] != "running":
            return data
        time.sleep(0.05)
    raise AssertionError(f"导出未在 {timeout}s 内结束")


def do_export(env, pid: int, body: dict | None = None) -> dict:
    r = env.client.post(f"/api/projects/{pid}/exports", json=body or {})
    assert r.status_code == 202, r.text
    return wait_export(env, r.json()["id"])


# ── PII 过滤单元（设计书 §9.4/§10）──


def test_pii_mask() -> None:
    # 110101199003071233 为校验位合法的身份证号（GB 11643 模 11 校验）
    text = "联系电话 13812345678，邮箱 a.b@example.com，身份证 110101199003071233"
    res = scan_and_filter(text, "mask")
    assert res.total_hits == 3
    assert res.hits == {"email": 1, "id_card": 1, "phone": 1}
    assert "[PHONE]" in res.text and "[EMAIL]" in res.text and "[ID_CARD]" in res.text
    assert "13812345678" not in res.text


def test_pii_id_card_checksum_rejects_false_positive() -> None:
    """审查第 2 轮 L3：18 位订单号/流水号（校验位不合法）不得标记为身份证。"""
    res = scan_and_filter("订单 99999919900307123X 已发货", "mask")
    assert res.hits.get("id_card") is None
    # 已知局限（docstring 已述）：18 位数字仍会被银行卡模式兜住 → drop 有误杀风险
    assert res.hits.get("bank_card") == 1


def test_pii_bank_card() -> None:
    res = scan_and_filter("卡号 6222021234567890123 结束", "mask")
    assert res.hits.get("bank_card") == 1
    assert "[BANK_CARD]" in res.text


def test_pii_drop_and_off() -> None:
    text = "含手机 13911112222 的行"
    assert scan_and_filter(text, "drop").text is None
    off = scan_and_filter(text, "off")
    assert off.text == text and off.total_hits == 0
    # 无命中：drop 不剔除
    clean = scan_and_filter("普通文本", "drop")
    assert clean.text == "普通文本" and clean.total_hits == 0


# ── 基础导出流程 ──


def test_export_basic_flow(env) -> None:
    pid = make_project(env)
    ids = add_completed(
        pid,
        [
            ("题一", "回答一", "你是老师", None),
            ("题二", "回答二", None, None),
            ("题三", "回答三", None, None),
        ],
    )
    job = do_export(env, pid)
    assert job["status"] == "completed"
    assert job["row_count"] == 3

    # JSONL 内容：messages 格式（§9.2）
    out_dir = job["output_dir"]
    assert out_dir
    lines = (
        Path(out_dir) / "distillation_dataset.jsonl"
    ).read_text(encoding="utf-8")
    rows = [json.loads(l) for l in lines.splitlines() if l.strip()]
    assert len(rows) == 3
    first = rows[0]["messages"]
    assert first[0] == {"role": "system", "content": "你是老师"}
    assert {"role": "user", "content": "题一"} in first
    assert {"role": "assistant", "content": "回答一"} in first
    # 无 system 的记录不含 system 角色
    no_sys = [r for r in rows if r["messages"][0]["role"] == "user"]
    assert len(no_sys) == 2

    # manifest（§9.5：模型/时间/筛选/行数/哈希/批次来源）
    manifest = json.loads(
        (Path(job["manifest_path"])).read_text(encoding="utf-8")
    )
    assert manifest["total_rows"] == 3
    assert manifest["project_id"] == pid
    assert manifest["files"][0]["rows"] == 3
    assert len(manifest["files"][0]["sha256"]) == 64
    assert manifest["gates"]["eligible"] == 3
    assert manifest["gates"]["final"] == 3
    assert manifest["split"]["enabled"] is False

    # 列表端点
    lst = env.client.get(f"/api/projects/{pid}/exports").json()
    assert len(lst["exports"]) == 1
    assert lst["exports"][0]["files"] == [
        "distillation_dataset.jsonl",
        "manifest.json",
    ]
    assert len(ids) == 3


def test_export_download_and_traversal_guard(env) -> None:
    pid = make_project(env)
    add_completed(pid, [("题", "答", None, None)])
    job = do_export(env, pid)
    jid = job["id"]

    r = env.client.get(f"/api/exports/{jid}/files/distillation_dataset.jsonl")
    assert r.status_code == 200
    assert "题" in r.text

    r2 = env.client.get(f"/api/exports/{jid}/files/manifest.json")
    assert r2.status_code == 200

    # 不存在的文件 → 404
    assert env.client.get(f"/api/exports/{jid}/files/nope.txt").status_code == 404
    # 服务层路径穿越防护
    from app.services.export_service import ExportServiceError, get_export_file

    try:
        get_export_file(jid, "..\\manifest.json")
        raise AssertionError("路径穿越未被拒绝")
    except ExportServiceError as e:
        assert e.status_code == 404


# ── 门禁（设计书 §9.4）──


def test_export_gates_filters(env) -> None:
    pid = make_project(env)
    add_completed(
        pid,
        [
            ("正常题", "足够长的正常回答", None, None),
            ("空响应", "", None, None),  # 门禁 1：响应为空
            ("空白响应", "   \x00\x01  ", None, None),  # 门禁 2：清理后为空
            ("太短", "短", None, None),  # 门禁 3：min_response_chars
            ("驳回题", "被驳回的回答", None, None),  # 门禁 4：抽检驳回
            ("未抽检", "未抽检的回答", None, None),  # include_unreviewed=False
            ("标签不符", "标签不符的回答", None, {"cat": "other"}),  # 门禁 5
            ("标签匹配", "标签匹配的回答", None, {"cat": "math"}),
        ],
    )
    # 标记驳回
    with Session(get_engine()) as s:
        recs = {r.prompt_text: r for r in s.exec(select(PromptRecord)).all()}
        recs["驳回题"].metadata_json = json.dumps(
            {"_review": {"approved": False}}, ensure_ascii=False
        )
        s.add(recs["驳回题"])
        s.commit()

    # preview A：长度 + 标签筛选（默认含未抽检、剔除驳回；tag=仅保留匹配项）
    prev = env.client.post(
        f"/api/projects/{pid}/exports/preview",
        json={"min_response_chars": 3, "tag": "cat=math"},
    )
    assert prev.status_code == 200
    g = prev.json()["gates"]
    assert g["eligible"] == 8
    assert g["final"] == 1  # 仅「标签匹配」通过全部门禁
    assert g["too_short"] == 1
    assert g["format_dropped"] == 1
    assert g["rejected_excluded"] == 1
    assert g["tag_dropped"] == 3  # 正常题/未抽检/标签不符（无 cat=math）
    assert g["unreviewed_excluded"] == 0

    # preview B：仅导出已抽检 → 未抽检记录全部剔除
    prev_b = env.client.post(
        f"/api/projects/{pid}/exports/preview",
        json={"include_unreviewed": False},
    )
    gb = prev_b.json()["gates"]
    assert gb["final"] == 0
    assert gb["unreviewed_excluded"] == 5  # 正常/太短/未抽检/标签不符/标签匹配

    # preview 不建任务
    assert env.client.get(f"/api/projects/{pid}/exports").json()["exports"] == []

    # 正式导出（preview A 条件）
    job = do_export(env, pid, {"min_response_chars": 3, "tag": "cat=math"})
    assert job["row_count"] == 1
    lines = (
        Path(job["output_dir"])
        / "distillation_dataset.jsonl"
    ).read_text(encoding="utf-8")
    assert "标签匹配的回答" in lines
    assert "足够长的正常回答" not in lines
    assert "被驳回的回答" not in lines
    assert "标签不符的回答" not in lines


def test_export_response_dedup(env) -> None:
    pid = make_project(env)
    add_completed(
        pid,
        [
            ("题一", "完全相同的回答", None, None),
            ("题二", "完全相同的回答", None, None),
            ("题三", " 完全相同 的回答 ", None, None),  # 归一化后相同
            ("题四", "不同的回答", None, None),
        ],
    )
    # 开启响应去重（默认开）
    job = do_export(env, pid)
    assert job["row_count"] == 2

    # 关闭去重 → 4 行
    job2 = do_export(env, pid, {"dedup_responses": False})
    assert job2["row_count"] == 4


def test_export_pii_in_pipeline(env) -> None:
    pid = make_project(env)
    add_completed(
        pid,
        [
            ("隐私题", "联系我 13812345678 获取答案", None, None),
            ("干净题", "干净的回答", None, None),
            ("prompt 带手机 13911112222", "普通回答", None, None),
        ],
    )
    # mask：保留但脱敏（prompt 与响应都过滤，§10 防经 prompt 泄露）
    job = do_export(env, pid, {"pii_policy": "mask"})
    lines = (
        Path(job["output_dir"])
        / "distillation_dataset.jsonl"
    ).read_text(encoding="utf-8")
    assert "[PHONE]" in lines
    assert "13812345678" not in lines  # 响应中的手机号
    assert "13911112222" not in lines  # prompt 中的手机号
    manifest = json.loads(
        (Path(job["manifest_path"])).read_text(encoding="utf-8")
    )
    assert manifest["gates"]["pii"]["policy_hits"]["phone"] == 2

    # drop：含 PII 的整条剔除（prompt 或响应命中都剔除）
    job2 = do_export(env, pid, {"pii_policy": "drop"})
    assert job2["row_count"] == 1
    lines2 = (
        Path(job2["output_dir"])
        / "distillation_dataset.jsonl"
    ).read_text(encoding="utf-8")
    assert "干净的回答" in lines2
    assert "获取答案" not in lines2 and "普通回答" not in lines2


# ── train/val/test 划分（§9.1 隔离，防泄漏）──


def test_export_split_reproducible(env) -> None:
    pid = make_project(env)
    add_completed(pid, [(f"题{i}", f"回答内容{i}" * 3, None, None) for i in range(20)])

    job = do_export(env, pid, {"val_ratio": 0.2, "test_ratio": 0.1, "seed": 7})
    assert job["status"] == "completed"
    out = Path(job["output_dir"])
    names = sorted(p.name for p in out.iterdir())
    assert "distillation_dataset.train.jsonl" in names
    assert "distillation_dataset.val.jsonl" in names
    assert "distillation_dataset.test.jsonl" in names
    assert "distillation_dataset.jsonl" not in names

    def count(f: str) -> int:
        return len([l for l in (out / f).read_text(encoding="utf-8").splitlines() if l.strip()])

    n_train, n_val, n_test = count("distillation_dataset.train.jsonl"), count(
        "distillation_dataset.val.jsonl"
    ), count("distillation_dataset.test.jsonl")
    assert (n_train, n_val, n_test) == (14, 4, 2)
    # 无重叠
    prompts = set()
    for f in names:
        if f.startswith("distillation_dataset."):
            for l in (out / f).read_text(encoding="utf-8").splitlines():
                if l.strip():
                    u = json.loads(l)["messages"][1]["content"]
                    assert u not in prompts
                    prompts.add(u)
    assert len(prompts) == 20

    # 同 seed 可复现：再导一次，划分一致
    job2 = do_export(env, pid, {"val_ratio": 0.2, "test_ratio": 0.1, "seed": 7})
    out2 = Path(job2["output_dir"])
    assert count2(out2, "distillation_dataset.val.jsonl") == n_val


def count2(out, name: str) -> int:
    return len([l for l in (out / name).read_text(encoding="utf-8").splitlines() if l.strip()])


# ── 错误路径 ──


def test_export_errors(env) -> None:
    pid = make_project(env)
    # 无 completed 记录 → 409
    r = env.client.post(f"/api/projects/{pid}/exports", json={})
    assert r.status_code == 409
    assert "没有符合" in r.json()["detail"]

    # 项目不存在 → 404
    assert env.client.post("/api/projects/999999/exports", json={}).status_code == 404
    assert env.client.get("/api/projects/999999/exports").status_code == 404
    assert env.client.get("/api/exports/999999").status_code == 404

    # 非法参数 → 422
    assert (
        env.client.post(
            f"/api/projects/{pid}/exports", json={"pii_policy": "bad"}
        ).status_code
        == 422
    )
    assert (
        env.client.post(
            f"/api/projects/{pid}/exports", json={"val_ratio": 0.6, "test_ratio": 0.5}
        ).status_code
        == 422
    )
    assert (
        env.client.post(
            f"/api/projects/{pid}/exports/preview", json={"tag": "no-equals"}
        ).status_code
        == 422
    )


# ── 人工抽检标记（§9.4 门禁 4）──


def test_review_marks_and_stats(env) -> None:
    pid = make_project(env)
    ids = add_completed(
        pid,
        [("甲", "回答甲", None, None), ("乙", "回答乙", None, None), ("丙", "回答丙", None, None)],
    )
    # 初始：3 条未抽检
    st = env.client.get(f"/api/projects/{pid}/review-stats").json()
    assert st == {"approved": 0, "rejected": 0, "unreviewed": 3}

    r = env.client.patch(f"/api/records/{ids[0]}/review", json={"approved": True})
    assert r.status_code == 200
    assert r.json()["review"]["approved"] is True

    r = env.client.patch(f"/api/records/{ids[1]}/review", json={"approved": False})
    assert r.json()["review"]["approved"] is False

    st = env.client.get(f"/api/projects/{pid}/review-stats").json()
    assert st == {"approved": 1, "rejected": 1, "unreviewed": 1}

    # metadata 落库（_review 键，审查报告 §1 决策）
    with Session(get_engine()) as s:
        rec = s.get(PromptRecord, ids[0])
        meta = json.loads(rec.metadata_json)
        assert meta["_review"]["approved"] is True
        assert "reviewed_at" in meta["_review"]

    # 清除标记 → 回到未抽检
    env.client.patch(f"/api/records/{ids[0]}/review", json={"approved": None})
    st = env.client.get(f"/api/projects/{pid}/review-stats").json()
    assert st["approved"] == 0 and st["unreviewed"] == 2

    # 404
    assert env.client.patch("/api/records/999999/review", json={"approved": True}).status_code == 404


def test_export_respects_review(env) -> None:
    """默认 exclude_rejected=True：驳回记录不进数据集。"""
    pid = make_project(env)
    ids = add_completed(pid, [("保留", "保留的回答", None, None), ("驳回", "驳回的回答", None, None)])
    env.client.patch(f"/api/records/{ids[0]}/review", json={"approved": True})
    env.client.patch(f"/api/records/{ids[1]}/review", json={"approved": False})

    job = do_export(env, pid)
    assert job["row_count"] == 1
    lines = (
        Path(job["output_dir"])
        / "distillation_dataset.jsonl"
    ).read_text(encoding="utf-8")
    assert "保留的回答" in lines and "驳回的回答" not in lines

    # include_unreviewed=False：已通过的仍保留，驳回的照旧剔除
    job2 = do_export(env, pid, {"include_unreviewed": False})
    assert job2["row_count"] == 1


# ── 记录抽检状态筛选（复核页用）──


def test_records_review_filter(env) -> None:
    pid = make_project(env)
    ids = add_completed(
        pid, [("甲", "回答甲", None, None), ("乙", "回答乙", None, None), ("丙", "回答丙", None, None)]
    )
    env.client.patch(f"/api/records/{ids[0]}/review", json={"approved": True})
    env.client.patch(f"/api/records/{ids[1]}/review", json={"approved": False})

    def ids_of(**params) -> set[int]:
        r = env.client.get(
            f"/api/projects/{pid}/records",
            params={"status": "completed", **params},
        )
        assert r.status_code == 200, r.text
        return {rec["id"] for rec in r.json()["records"]}

    assert ids_of(review="approved") == {ids[0]}
    assert ids_of(review="rejected") == {ids[1]}
    assert ids_of(review="unreviewed") == {ids[2]}

    # brief 携带 review 字段
    rec = env.client.get(
        f"/api/projects/{pid}/records", params={"review": "approved"}
    ).json()["records"][0]
    assert rec["review"]["approved"] is True

    # 非法值 → 422
    assert (
        env.client.get(
            f"/api/projects/{pid}/records", params={"review": "bad"}
        ).status_code
        == 422
    )


# ── SSE 进度（§11 export.progress）──


def test_export_progress_sse(env) -> None:
    pid = make_project(env)
    add_completed(pid, [(f"题{i}", f"回答{i}" * 5, None, None) for i in range(30)])
    r = env.client.post(f"/api/projects/{pid}/exports", json={})
    assert r.status_code == 202
    jid = r.json()["id"]

    with env.client.stream(
        "GET", f"/api/projects/{pid}/exports/{jid}/progress"
    ) as resp:
        assert resp.status_code == 200
        frames = []
        cur_event = ""
        for line in resp.iter_lines():
            if line.startswith("event:"):
                cur_event = line[6:].strip()
            elif line.startswith("data:"):
                d = json.loads(line[5:].strip())
                d.setdefault("type", cur_event)
                frames.append(d)
            if any(f.get("type") in ("done", "failed") for f in frames):
                break
    types = [f.get("type") for f in frames]
    assert "snapshot" in types
    # 快照可能已见 completed（导出很快），此时以 snapshot 收尾；否则有 done
    snap = next(f for f in frames if f.get("type") == "snapshot")
    assert snap["job"]["status"] in ("running", "completed")
    if "done" in types:
        done = next(f for f in frames if f.get("type") == "done")
        assert done["rows"] == 30
    else:
        assert snap["job"]["status"] == "completed"