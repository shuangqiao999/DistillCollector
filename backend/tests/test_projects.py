"""项目 CRUD 测试（设计书 §6.1 + 审查补充：级联删除、api_key 只写）。"""
from __future__ import annotations

from sqlmodel import Session, select

from app.infra.db import get_engine
from app.infra import secrets
from app.models.tables import ImportBatch, Project, PromptRecord, QgenJob


def _create(env, name="测试项目", **kw):
    res = env.client.post("/api/projects", json={"name": name, **kw})
    assert res.status_code == 201, res.text
    return res.json()["project"]


def test_create_list_get(env) -> None:
    p = _create(env, "数学蒸馏", description="高中数学", teacher_model="gpt-4o")
    assert p["name"] == "数学蒸馏"
    assert p["teacher_model"] == "gpt-4o"
    assert p["stats"] if "stats" in p else True

    lst = env.client.get("/api/projects").json()
    assert len(lst["projects"]) == 1
    assert lst["projects"][0]["stats"]["total"] == 0

    one = env.client.get(f"/api/projects/{p['id']}").json()
    assert one["project"]["name"] == "数学蒸馏"
    assert one["stats"]["total"] == 0


def test_create_rejects_empty_name(env) -> None:
    assert env.client.post("/api/projects", json={"name": "  "}).status_code == 422


def test_patch_updates(env) -> None:
    p = _create(env)
    res = env.client.patch(
        f"/api/projects/{p['id']}",
        json={"name": "改名后", "teacher_endpoint": "http://127.0.0.1:9999/v1"},
    )
    assert res.status_code == 200
    body = res.json()["project"]
    assert body["name"] == "改名后"
    assert body["teacher_endpoint"] == "http://127.0.0.1:9999/v1"


def test_patch_404(env) -> None:
    assert env.client.patch("/api/projects/9999", json={"name": "x"}).status_code == 404


def test_api_key_write_only(env) -> None:
    """api_key 只写不读回（设计书 §10）。"""
    p = _create(env, api_key="sk-secret-123")
    assert "api_key" not in p
    assert p["has_api_key"] is True
    raw = env.client.get(f"/api/projects/{p['id']}").text
    assert "sk-secret-123" not in raw
    # 后端内部可读取（收集管线用）
    assert secrets.get_api_key(p["id"]) == "sk-secret-123"
    # 空字符串 = 清除
    env.client.patch(f"/api/projects/{p['id']}", json={"api_key": ""})
    assert secrets.get_api_key(p["id"]) is None


def test_delete_cascades(env) -> None:
    p = _create(env)
    pid = p["id"]
    with Session(get_engine()) as session:
        batch = ImportBatch(
            project_id=pid,
            source_filename="q.csv",
            source_format="csv",
            file_hash="h" * 64,
            stored_path=str(env.data_dir / "uploads" / "q.csv"),
        )
        session.add(batch)
        session.commit()
        session.refresh(batch)
        rec = PromptRecord(
            project_id=pid,
            batch_id=batch.id,
            prompt_text="1+1=?",
            prompt_hash="a" * 64,
        )
        session.add(rec)
        session.commit()
        # AI 出题任务（外键引用 project.id —— 删除项目必须一并清理）
        session.add(
            QgenJob(
                project_id=pid,
                plan_json="{}",
                status="completed",
                total_planned=1,
                model="m",
            )
        )
        session.commit()

    res = env.client.delete(f"/api/projects/{pid}")
    assert res.status_code == 200
    deleted = res.json()["deleted"]
    assert deleted["records"] == 1
    assert deleted["batches"] == 1
    assert deleted["qgen"] == 1

    assert env.client.get(f"/api/projects/{pid}").status_code == 404
    with Session(get_engine()) as session:
        assert session.exec(select(Project)).all() == []
        assert session.exec(select(ImportBatch)).all() == []
        assert session.exec(select(PromptRecord)).all() == []
        assert session.exec(select(QgenJob)).all() == []


def test_dedup_unique_constraint(env) -> None:
    """UNIQUE(project_id, prompt_hash)（设计书 §4.3）由存储层兜底。"""
    from sqlalchemy.exc import IntegrityError

    p = _create(env)
    pid = p["id"]
    with Session(get_engine()) as session:
        session.add(
            PromptRecord(project_id=pid, prompt_text="dup", prompt_hash="b" * 64)
        )
        session.commit()
        session.add(
            PromptRecord(project_id=pid, prompt_text="dup", prompt_hash="b" * 64)
        )
        try:
            session.commit()
            raised = False
        except IntegrityError:
            raised = True
        assert raised, "重复 prompt_hash 应被唯一约束拒绝"