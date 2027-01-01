"""设置 API 测试 — 供应商预设 / 全局教师配置 / 模型列表拉取 / 全局 Key 回退。

参照 Memora 设置页「供应商预设 + 拉取模型列表」能力（DistillCollector 增补：
拉取结果随配置缓存，供新建项目下拉框选择）。
"""
from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from sqlmodel import Session

from app.domain.providers import PROVIDER_CATALOG, clean_api_key, fetch_models
from app.domain.teacher_clients import TeacherAPIError
from app.infra import secrets
from app.infra.db import get_engine
from app.models.tables import PromptRecord
from app.services.collect_service import CollectOptions, start_collection

FAST = CollectOptions(
    concurrency=1, qps=0, max_retries=1, timeout_s=5, backoff_base_s=0.0
)


# ── 辅助 ──


def make_project(env, **kw) -> int:
    r = env.client.post(
        "/api/projects",
        json={
            "name": "p",
            "teacher_model": "m",
            "teacher_endpoint": "http://teacher.local/v1",
            **kw,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["project"]["id"]


def add_record(pid: int, text: str, h: str) -> None:
    with Session(get_engine()) as s:
        s.add(
            PromptRecord(
                project_id=pid,
                prompt_text=text,
                prompt_hash=h,
                metadata_json="{}",
                status="pending",
            )
        )
        s.commit()


def wait_inactive(env, pid: int, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = env.client.get(f"/api/projects/{pid}/collect/status")
        assert st.status_code == 200, st.text
        if not st.json()["active"]:
            return
        time.sleep(0.05)
    raise AssertionError(f"收集未在 {timeout}s 内结束")


def echo_transport(seen: list) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )

    return httpx.MockTransport(handler)


# ── 预设目录 ──


def test_providers_endpoint(env) -> None:
    r = env.client.get("/api/settings/providers")
    assert r.status_code == 200
    providers = r.json()["providers"]
    slugs = {p["slug"] for p in providers}
    assert {"deepseek", "ollama", "lmstudio", "custom"} <= slugs
    assert slugs == set(PROVIDER_CATALOG)
    ollama = next(p for p in providers if p["slug"] == "ollama")
    assert ollama["needs_key"] is False and ollama["is_local"] is True


def test_clean_api_key_mask() -> None:
    assert clean_api_key(None) == ""
    assert clean_api_key("  ") == ""
    assert clean_api_key("****") == ""
    assert clean_api_key("••••••") == ""
    assert clean_api_key(" sk-real ") == "sk-real"


# ── 全局教师配置读写 ──


def test_teacher_settings_roundtrip(env) -> None:
    r = env.client.put(
        "/api/settings/teacher",
        json={
            "provider": "deepseek",
            "model": "deepseek-chat",
            "api_key": "sk-abc",
            "models": ["deepseek-chat", "deepseek-reasoner"],
        },
    )
    assert r.status_code == 200, r.text
    s = r.json()["settings"]
    # 预设未填地址 → 回退预设默认端点
    assert s["base_url"] == "https://api.deepseek.com/v1"
    assert s["provider"] == "deepseek" and s["model"] == "deepseek-chat"
    assert s["models"] == ["deepseek-chat", "deepseek-reasoner"]
    assert s["has_api_key"] is True
    assert "api_key" not in s  # 明文 Key 永不回传

    g = env.client.get("/api/settings/teacher").json()["settings"]
    assert g == s
    assert secrets.get_global_api_key() == "sk-abc"


def test_teacher_settings_key_semantics(env) -> None:
    env.client.put(
        "/api/settings/teacher", json={"base_url": "https://x/v1", "api_key": "sk-1"}
    )
    # 掩码占位回传 = 不修改
    r = env.client.put(
        "/api/settings/teacher", json={"base_url": "https://x/v1", "api_key": "****"}
    )
    assert r.json()["settings"]["has_api_key"] is True
    assert secrets.get_global_api_key() == "sk-1"
    # 空串 = 清除
    r2 = env.client.put(
        "/api/settings/teacher", json={"base_url": "https://x/v1", "api_key": ""}
    )
    assert r2.json()["settings"]["has_api_key"] is False
    assert secrets.get_global_api_key() is None


def test_put_unknown_provider_422(env) -> None:
    r = env.client.put("/api/settings/teacher", json={"provider": "nope"})
    assert r.status_code == 422


def test_models_list_capped_and_deduped(env) -> None:
    r = env.client.put(
        "/api/settings/teacher",
        json={"base_url": "https://x/v1", "models": [" a ", "a", "", "b"] * 3},
    )
    assert r.json()["settings"]["models"] == ["a", "b"]


# ── 模型列表拉取（API 层：回退已存配置/Key）──


def test_fetch_models_uses_saved_settings(env, monkeypatch) -> None:
    # 无配置且未填地址 → 422
    r0 = env.client.post("/api/settings/teacher/fetch-models", json={})
    assert r0.status_code == 422

    calls: dict = {}

    async def fake_fetch(base_url, api_key="", timeout_s=15.0, transport=None):
        calls["base"] = base_url
        calls["key"] = api_key
        return ["m1", "m2"]

    monkeypatch.setattr("app.api.settings.fetch_models", fake_fetch)

    env.client.put(
        "/api/settings/teacher",
        json={"base_url": "https://saved/v1", "api_key": "sk-saved"},
    )
    # 留空 → 回退已存端点与已存 Key
    r = env.client.post("/api/settings/teacher/fetch-models", json={})
    assert r.status_code == 200 and r.json()["models"] == ["m1", "m2"]
    assert calls == {"base": "https://saved/v1", "key": "sk-saved"}

    # 显式 base_url 覆盖（无 scheme 端点在此规范化）；Key 仍回退已存
    r2 = env.client.post(
        "/api/settings/teacher/fetch-models",
        json={"base_url": "localhost:9/v1", "api_key": "****"},
    )
    assert r2.status_code == 200
    assert calls["base"] == "http://localhost:9/v1"
    assert calls["key"] == "sk-saved"

    # 拉取只读不写：模型缓存不被本端点改动
    g = env.client.get("/api/settings/teacher").json()["settings"]
    assert g["models"] == []


def test_fetch_models_error_mapping(env, monkeypatch) -> None:
    env.client.put("/api/settings/teacher", json={"base_url": "https://x/v1"})

    async def fail_http(base_url, api_key="", timeout_s=15.0, transport=None):
        raise TeacherAPIError("HTTP 401: invalid key", status_code=401)

    monkeypatch.setattr("app.api.settings.fetch_models", fail_http)
    r = env.client.post("/api/settings/teacher/fetch-models", json={})
    assert r.status_code == 400
    assert "401" in r.json()["detail"]

    async def fail_conn(base_url, api_key="", timeout_s=15.0, transport=None):
        raise TeacherAPIError("网络错误：无法连接", timeout=True)

    monkeypatch.setattr("app.api.settings.fetch_models", fail_conn)
    r2 = env.client.post("/api/settings/teacher/fetch-models", json={})
    assert r2.status_code == 502


# ── fetch_models 单元（MockTransport：解析/回退/错误）──


def test_fetch_models_openai_parse_dedupe_sort() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        assert request.headers.get("authorization") == "Bearer sk-x"
        return httpx.Response(
            200,
            json={"data": [{"id": "b"}, {"id": "a"}, {"id": "b"}, {"no_key": 1}]},
        )

    models = asyncio.run(
        fetch_models("https://x.example/v1", "sk-x", transport=httpx.MockTransport(handler))
    )
    assert models == ["a", "b"]


def test_fetch_models_ollama_native_fallback() -> None:
    """base 无 /v1 → /models 与 /v1/models 404 后回退 Ollama 原生 /api/tags。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(
                200, json={"models": [{"name": "qwen2.5:7b"}, {"name": "llama3:8b"}]}
            )
        return httpx.Response(404, json={"error": "not found"})

    models = asyncio.run(
        fetch_models("http://localhost:11434", "", transport=httpx.MockTransport(handler))
    )
    assert models == ["llama3:8b", "qwen2.5:7b"]


def test_fetch_models_empty_list_is_valid() -> None:
    """200 但空列表是合法状态（如 Ollama 尚未拉取模型），不得报错。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    models = asyncio.run(
        fetch_models("http://localhost:11434/v1", "", transport=httpx.MockTransport(handler))
    )
    assert models == []


def test_fetch_models_all_candidates_fail() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "no"})

    with pytest.raises(TeacherAPIError) as ei:
        asyncio.run(
            fetch_models("http://x/v1", "", transport=httpx.MockTransport(handler))
        )
    assert "404" in str(ei.value)


def test_fetch_models_empty_endpoint() -> None:
    with pytest.raises(TeacherAPIError):
        asyncio.run(fetch_models("   "))


# ── 收集管线：全局 Key 回退（项目级优先）──


def test_collect_falls_back_to_global_key(env) -> None:
    pid = make_project(env)
    add_record(pid, "题目一", "h" * 64)

    seen: list = []
    secrets.set_global_api_key("sk-global")
    start_collection(pid, FAST, transport=echo_transport(seen))
    wait_inactive(env, pid)
    assert seen == ["Bearer sk-global"]

    # 项目级 Key 配置后优先于全局
    secrets.set_api_key(pid, "sk-proj")
    add_record(pid, "题目二", "g" * 64)
    start_collection(pid, FAST, transport=echo_transport(seen))
    wait_inactive(env, pid)
    assert seen[-1] == "Bearer sk-proj"