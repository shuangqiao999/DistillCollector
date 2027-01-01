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
from typing import Any, Callable, Protocol, runtime_checkable
from urllib.parse import urlparse

import httpx

from ..config import config

logger = logging.getLogger("distill.teacher")

# 用量上报钩子：{"model", "prompt_tokens", "completion_tokens",
# "total_tokens", "reasoning_tokens"}（服务未上报时 tokens 全 0，次数必记）
UsageSink = Callable[[dict], None]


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


def _to_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _usage_dict(model: str, prompt: int, completion: int, reasoning: int = 0) -> dict:
    return {
        "model": str(model or "")[:100],
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "reasoning_tokens": min(reasoning, completion),  # 输出子集，钳制防脏数据
    }


def extract_openai_usage(data: Any, model: str) -> dict:
    """OpenAI 兼容响应 usage 提取（未上报 → tokens 全 0，调用次数必记）。

    reasoning 取 completion_tokens_details.reasoning_tokens（OpenAI 约定，
    输出 tokens 的子集）；total 缺失时以 prompt+completion 兜底。
    """
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return _usage_dict(model, 0, 0)
    prompt = _to_int(usage.get("prompt_tokens"))
    completion = _to_int(usage.get("completion_tokens"))
    total = _to_int(usage.get("total_tokens")) or prompt + completion
    details = usage.get("completion_tokens_details")
    reasoning = (
        _to_int(details.get("reasoning_tokens")) if isinstance(details, dict) else 0
    )
    out = _usage_dict(model, prompt, completion, reasoning)
    if total != prompt + completion:
        out["total_tokens"] = total  # 服务端上报值优先（可能含缓存折抵等）
    return out


def extract_ollama_usage(data: Any, model: str) -> dict:
    """Ollama 原生响应：prompt_eval_count / eval_count（无思考 tokens）。"""
    if not isinstance(data, dict):
        return _usage_dict(model, 0, 0)
    prompt = _to_int(data.get("prompt_eval_count"))
    completion = _to_int(data.get("eval_count"))
    return _usage_dict(model, prompt, completion)


class OpenAICompatClient:
    """OpenAI 兼容 /chat/completions 客户端。"""

    def __init__(
        self,
        endpoint: str,
        model: str,
        api_key: str | None = None,
        timeout_s: float | None = None,
        transport: httpx.BaseTransport | None = None,
        on_usage: UsageSink | None = None,
    ) -> None:
        base = (endpoint or "").strip().rstrip("/")
        # 用户若直接给了完整 completions URL，回退到其目录
        if base.lower().endswith("/chat/completions"):
            base = base[: -len("/chat/completions")]
        self._model = model
        self._api_key = api_key
        self._on_usage = on_usage
        self._cap = config.collect_raw_cap_chars
        self._client = httpx.AsyncClient(
            base_url=base,
            timeout=timeout_s or config.collect_request_timeout_s,
            transport=transport,
        )

    def _report_usage(self, data: Any) -> None:
        """用量上报（失败绝不影响主流程——计量是旁路）。"""
        if self._on_usage is None:
            return
        try:
            self._on_usage(extract_openai_usage(data, self._model))
        except Exception:  # noqa: BLE001
            logger.warning("token 用量记录失败", exc_info=True)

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
        self._report_usage(data)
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
        on_usage: UsageSink | None = None,
    ) -> None:
        parsed = urlparse((endpoint or "").strip())
        origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else (endpoint or "").strip().rstrip("/")
        self._model = model
        self._on_usage = on_usage
        self._cap = config.collect_raw_cap_chars
        self._client = httpx.AsyncClient(
            base_url=origin,
            timeout=timeout_s or config.collect_request_timeout_s,
            transport=transport,
        )

    def _report_usage(self, data: Any) -> None:
        """用量上报（失败绝不影响主流程——计量是旁路）。"""
        if self._on_usage is None:
            return
        try:
            self._on_usage(extract_ollama_usage(data, self._model))
        except Exception:  # noqa: BLE001
            logger.warning("token 用量记录失败", exc_info=True)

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
        self._report_usage(data)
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
    on_usage: UsageSink | None = None,
) -> OpenAICompatClient | OllamaClient:
    """按端点形态选择客户端（审查报告 §2 决策：Ollama 原生 + OpenAI 兼容）。

    on_usage：token 用量上报钩子（参照 Memora 计量设计）——每次成功调用
    回调一次，服务未上报 usage 时 tokens 记 0、次数必记。
    """
    endpoint = normalize_endpoint(endpoint)  # 审查第 2 轮 L4：构造期兜底
    if is_ollama_native(endpoint):
        return OllamaClient(endpoint, model, api_key, timeout_s, transport, on_usage)
    return OpenAICompatClient(endpoint, model, api_key, timeout_s, transport, on_usage)