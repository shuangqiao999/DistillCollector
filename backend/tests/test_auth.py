"""鉴权测试（设计书 §7.2/§10：Bearer token + nonce 一次性换取）。"""
from __future__ import annotations

from app.config import config


def test_dev_mode_no_auth(env) -> None:
    res = env.client.get("/api/projects")
    assert res.status_code == 200


def test_desktop_mode_requires_token(env, monkeypatch) -> None:
    monkeypatch.setenv("DISTILL_DESKTOP", "1")
    assert env.client.get("/api/projects").status_code == 401
    assert env.client.get("/api/projects", headers={"Authorization": "wrong"}).status_code == 401
    ok = env.client.get(
        "/api/projects", headers={"Authorization": f"Bearer {env.token}"}
    )
    assert ok.status_code == 200


def test_exchange_nonce_one_shot(env) -> None:
    config.nonce = "test-nonce-123"
    # 错误 nonce 拒绝
    assert env.client.post(
        "/api/auth/exchange", json={"nonce": "bad"}
    ).status_code == 401
    # 正确 nonce 换取 token
    res = env.client.post("/api/auth/exchange", json={"nonce": "test-nonce-123"})
    assert res.status_code == 200
    assert res.json()["token"] == env.token
    # 一次性：nonce 已销毁，重放拒绝
    assert env.client.post(
        "/api/auth/exchange", json={"nonce": "test-nonce-123"}
    ).status_code == 401


def test_exchange_dev_mode_issues_token(env) -> None:
    """开发模式（无 nonce）直接发放 token，便于联调。"""
    config.nonce = None
    res = env.client.post("/api/auth/exchange", json={"nonce": ""})
    assert res.status_code == 200
    assert res.json()["token"] == env.token


def test_shutdown_requires_auth_in_desktop(env, monkeypatch) -> None:
    monkeypatch.setenv("DISTILL_DESKTOP", "1")
    # 未授权不能触发停机（避免本机任意进程杀掉 sidecar）
    assert env.client.post("/api/shutdown").status_code == 401