"""教师模型供应商预设目录与模型列表拉取（参照 Memora core/providers.py）。

- PROVIDER_CATALOG：内置 OpenAI 兼容供应商端点（唯一来源，设置页下拉框用）。
- fetch_models：GET {base}/models（OpenAI 兼容标准）→ 依次回退
  {origin}/v1/models 与 Ollama 原生 /api/tags，兼容三种常见形态。
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from .teacher_clients import TeacherAPIError, normalize_endpoint


@dataclass(frozen=True)
class ProviderDef:
    slug: str
    name: str
    base_url: str = ""
    needs_key: bool = True
    is_local: bool = False
    note: str = ""


# 端点与 Memora 内置目录保持一致（全部走 OpenAI 兼容协议 /v1）
PROVIDER_CATALOG: dict[str, ProviderDef] = {
    "deepseek": ProviderDef(
        "deepseek", "DeepSeek 深度求索", "https://api.deepseek.com/v1"
    ),
    "kimi": ProviderDef("kimi", "Kimi 月之暗面", "https://api.moonshot.cn/v1"),
    "zhipu": ProviderDef(
        "zhipu", "智谱AI GLM", "https://open.bigmodel.cn/api/paas/v4"
    ),
    "dashscope": ProviderDef(
        "dashscope",
        "阿里云百炼 DashScope",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
    ),
    "siliconflow": ProviderDef(
        "siliconflow", "硅基流动 SiliconFlow", "https://api.siliconflow.cn/v1"
    ),
    "volcengine": ProviderDef(
        "volcengine", "火山引擎·豆包", "https://ark.cn-beijing.volces.com/api/v3"
    ),
    "qianfan": ProviderDef("qianfan", "百度千帆", "https://qianfan.baidubce.com/v2"),
    "hunyuan": ProviderDef(
        "hunyuan", "腾讯混元", "https://hunyuan.cloud.tencent.com/v1"
    ),
    "openai": ProviderDef("openai", "OpenAI", "https://api.openai.com/v1"),
    "ollama": ProviderDef(
        "ollama",
        "Ollama（本地）",
        "http://localhost:11434/v1",
        needs_key=False,
        is_local=True,
        note="本地运行，无需 API Key",
    ),
    "lmstudio": ProviderDef(
        "lmstudio",
        "LM Studio（本地）",
        "http://127.0.0.1:1234/v1",
        needs_key=False,
        is_local=True,
        note="本地运行，无需 API Key",
    ),
    "custom": ProviderDef(
        "custom",
        "自定义 OpenAI 兼容",
        "",
        needs_key=False,
        note="填写任意 OpenAI 兼容服务地址",
    ),
}


def provider_list() -> list[dict]:
    """对外预设目录（序列化）。"""
    return [
        {
            "slug": d.slug,
            "name": d.name,
            "base_url": d.base_url,
            "needs_key": d.needs_key,
            "is_local": d.is_local,
            "note": d.note,
        }
        for d in PROVIDER_CATALOG.values()
    ]


def clean_api_key(key: str | None) -> str:
    """Key 清洗：空串与掩码占位（**** / ••••）一律视为「未提供」。

    前端「只写不读回」约定下，编辑态会把已存储 Key 显示为掩码；
    回传掩码不得覆盖真实 Key（对齐 Memora `startswith("****")` 判定）。
    """
    k = (key or "").strip()
    if not k or k.startswith("****") or set(k) <= set("•*"):
        return ""
    return k


def _parse_models(data: object, kind: str) -> list[str]:
    """解析模型列表响应：OpenAI 风格 data[].id / Ollama 风格 models[].name。"""
    out: list[str] = []
    if isinstance(data, dict):
        items = data.get("data") if kind == "openai" else data.get("models")
        if isinstance(items, list):
            for m in items:
                if isinstance(m, dict):
                    name = m.get("id") or m.get("name")
                    if name:
                        out.append(str(name))
    return out


async def fetch_models(
    base_url: str,
    api_key: str = "",
    timeout_s: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[str]:
    """拉取可用模型列表（设置页「拉取模型」按钮；参照 Memora fetch_model_list）。

    解析顺序：
    1. GET {base}/models —— OpenAI 兼容标准（base 含 /v1 时首选）
    2. GET {origin}/v1/models —— base 未带 /v1 前缀时补全再试
    3. GET {origin}/api/tags —— Ollama 原生（旧版无 OpenAI 兼容层）

    任一候选返回 200 即以其结果为准（空列表是合法状态，如 Ollama 尚未
    拉取模型）；全部失败抛 TeacherAPIError（消息含最后一次候选的错误）。
    transport 仅供测试注入 MockTransport。
    """
    key = clean_api_key(api_key)
    base = normalize_endpoint(base_url).rstrip("/")
    if not base:
        raise TeacherAPIError("端点地址为空")
    headers = {"Authorization": f"Bearer {key}"} if key else {}

    try:
        parsed = urlparse(base)
    except ValueError as e:
        raise TeacherAPIError(f"端点地址非法: {base}") from e
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else base

    candidates: list[tuple[str, str]] = [(f"{base}/models", "openai")]
    if not parsed.path.rstrip("/").endswith("/v1"):
        candidates.append((f"{origin}/v1/models", "openai"))
    candidates.append((f"{origin}/api/tags", "ollama"))

    last_err = ""
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
        for url, kind in candidates:
            try:
                res = await client.get(url, headers=headers)
            except httpx.TimeoutException as e:
                raise TeacherAPIError(
                    "请求超时：无法连接模型服务", timeout=True
                ) from e
            except httpx.HTTPError as e:
                raise TeacherAPIError(
                    f"网络错误：无法连接模型服务（{e.__class__.__name__}）"
                ) from e
            if res.status_code != 200:
                last_err = f"{url} → HTTP {res.status_code}"
                continue
            try:
                data = res.json()
            except ValueError:
                last_err = f"{url} → 响应不是合法 JSON"
                continue
            return sorted(set(_parse_models(data, kind)))
    raise TeacherAPIError(f"未能拉取模型列表：{last_err}")