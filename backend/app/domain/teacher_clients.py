"""教师模型客户端 — 设计书 §8.3 TeacherClient Protocol。

- OpenAICompatClient：POST {endpoint}/chat/completions
  （覆盖 OpenAI / vLLM / Ollama 的 OpenAI 兼容层 / 任意 OpenAI 兼容服务）
- OllamaClient：原生 POST {origin}/api/chat

约定：
- complete() 返回 (响应文本, 原始响应 JSON 字符串截断后)。
- 网络/HTTP 错误统一抛 TeacherAPIError（带 retryable 标志供调度器决策）。
- transport 参数仅供测试注入 MockTransport（设计书 §14：Mock 教师模型）。
"""
from __future__ import annotations

import json
import logging
from typing import Protocol, runtime_checkable
from urllib.parse import urlparse

import httpx

from ..config import config

logger = logging.getLogger("distill.teacher")


def normalize_endpoint(endpoint: str) -> str:
    """端点规范化（审查第 2 轮 L4）：缺 scheme 时补全 http://。

    urlparse 对无 scheme 端点行为怪异：`localhost:11434/x` 把 "localhost"
    当 scheme（netloc 为空），`127.0.0.1:11434/x` 整体落入 path——两者都会
    让 httpx 抛出非 TeacherAPIError 的未分类异常（绕过重试分类，记录以
    「内部错误」失败）。保存项目时与客户端构造时双重兜底。
    """
    e = (endpoint or "").strip()
    if e and "://" not in e:
        e = "http://" + e
    return e


class TeacherAPIError(Exception):
    """教师模型调用错误。retryable=False 表示重试无意义（4xx 配置类错误）。"""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        retryable: bool = True,
        timeout: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.timeout = timeout


@runtime_checkable
class TeacherClient(Protocol):
    async def complete(
        self, system: str | None, prompt: str
    ) -> tuple[str, str]: ...

    async def aclose(self) -> None: ...


def _cap(text: str | None, cap: int) -> str | None:
    if text is None:
        return None
    return text[:cap]


class OpenAICompatClient:
    """OpenAI 兼容 /chat/completions 客户端。"""

    def __init__(
        self,
        endpoint: str,
        model: str,
        api_key: str | None = None,
        timeout_s: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        base = (endpoint or "").strip().rstrip("/")
        # 用户若直接给了完整 completions URL，回退到其目录
        if base.lower().endswith("/chat/completions"):
            base = base[: -len("/chat/completions")]
        self._model = model
        self._api_key = api_key
        self._cap = config.collect_raw_cap_chars
        self._client = httpx.AsyncClient(
            base_url=base,
            timeout=timeout_s or config.collect_request_timeout_s,
            transport=transport,
        )

    async def complete(
        self, system: str | None, prompt: str
    ) -> tuple[str, str]:
        messages: list[dict] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload = {"model": self._model, "messages": messages, "stream": False}
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            res = await self._client.post(
                "/chat/completions", json=payload, headers=headers
            )
        except httpx.TimeoutException as e:
            raise TeacherAPIError(
                f"请求超时: {e.__class__.__name__}", timeout=True
            ) from e
        except httpx.HTTPError as e:
            raise TeacherAPIError(f"网络错误: {e}") from e

        if res.status_code != 200:
            # 5xx / 429 可重试；4xx 配置类错误重试无意义
            retryable = res.status_code >= 500 or res.status_code == 429
            raise TeacherAPIError(
                f"HTTP {res.status_code}: {res.text[:300]}",
                status_code=res.status_code,
                retryable=retryable,
            )
        try:
            data = res.json()
        except ValueError as e:
            raise TeacherAPIError("响应不是合法 JSON") from e
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise TeacherAPIError(
                "响应结构异常：缺少 choices[0].message.content"
            ) from e
        if text is None:
            text = ""
        return str(text), _cap(json.dumps(data, ensure_ascii=False), self._cap)  # type: ignore[arg-type]

    async def aclose(self) -> None:
        await self._client.aclose()


class OllamaClient:
    """Ollama 原生 /api/chat 客户端（无需 API Key）。"""

    def __init__(
        self,
        endpoint: str,
        model: str,
        api_key: str | None = None,
        timeout_s: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        parsed = urlparse((endpoint or "").strip())
        origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else (endpoint or "").strip().rstrip("/")
        self._model = model
        self._cap = config.collect_raw_cap_chars
        self._client = httpx.AsyncClient(
            base_url=origin,
            timeout=timeout_s or config.collect_request_timeout_s,
            transport=transport,
        )

    async def complete(
        self, system: str | None, prompt: str
    ) -> tuple[str, str]:
        messages: list[dict] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload = {"model": self._model, "messages": messages, "stream": False}
        try:
            res = await self._client.post("/api/chat", json=payload)
        except httpx.TimeoutException as e:
            raise TeacherAPIError(
                f"请求超时: {e.__class__.__name__}", timeout=True
            ) from e
        except httpx.HTTPError as e:
            raise TeacherAPIError(f"网络错误: {e}") from e

        if res.status_code != 200:
            retryable = res.status_code >= 500 or res.status_code == 429
            raise TeacherAPIError(
                f"HTTP {res.status_code}: {res.text[:300]}",
                status_code=res.status_code,
                retryable=retryable,
            )
        try:
            data = res.json()
        except ValueError as e:
            raise TeacherAPIError("响应不是合法 JSON") from e
        try:
            text = data["message"]["content"]
        except (KeyError, TypeError) as e:
            raise TeacherAPIError("响应结构异常：缺少 message.content") from e
        if text is None:
            text = ""
        return str(text), _cap(json.dumps(data, ensure_ascii=False), self._cap)  # type: ignore[arg-type]

    async def aclose(self) -> None:
        await self._client.aclose()


def is_ollama_native(endpoint: str) -> bool:
    """端点路径以 /api/chat 或 /api/generate 结尾 → Ollama 原生协议。"""
    try:
        path = urlparse(normalize_endpoint(endpoint)).path.lower().rstrip("/")
    except ValueError:
        return False
    return path.endswith("/api/chat") or path.endswith("/api/generate")


def make_teacher_client(
    endpoint: str,
    model: str,
    api_key: str | None = None,
    timeout_s: float | None = None,
    transport: httpx.BaseTransport | None = None,
) -> OpenAICompatClient | OllamaClient:
    """按端点形态选择客户端（审查报告 §2 决策：Ollama 原生 + OpenAI 兼容）。"""
    endpoint = normalize_endpoint(endpoint)  # 审查第 2 轮 L4：构造期兜底
    if is_ollama_native(endpoint):
        return OllamaClient(endpoint, model, api_key, timeout_s, transport)
    return OpenAICompatClient(endpoint, model, api_key, timeout_s, transport)