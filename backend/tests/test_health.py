"""健康检查测试（设计书 §7.1：壳以此探活）。"""
from __future__ import annotations


def test_health(env) -> None:
    res = env.client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["app"] == "distill-collector"
    assert body["version"]


def test_health_exempt_from_auth(env, monkeypatch) -> None:
    monkeypatch.setenv("DISTILL_DESKTOP", "1")
    res = env.client.get("/health")
    assert res.status_code == 200