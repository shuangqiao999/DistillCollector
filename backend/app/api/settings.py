"""设置 API — 全局教师模型配置与供应商预设（参照 Memora 设置页）。

- GET  /api/settings/providers             → 内置供应商预设目录（唯一来源）
- GET  /api/settings/teacher               → 全局教师配置（不含明文 Key，只给 has_api_key）
- PUT  /api/settings/teacher               → 保存全局教师配置（api_key 只写不读回）
- POST /api/settings/teacher/fetch-models  → 拉取模型列表（字段留空回退已存配置/已存 Key）

设计要点：
- api_key 语义与项目级一致：None/掩码占位 = 不修改；"" = 清除；其余 = 覆盖。
- 拉取到的模型列表随配置缓存（models 字段），供「新建项目」下拉框选择，
  无需每次打开项目页都重新联网拉取。
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session

from ..domain.providers import (
    PROVIDER_CATALOG,
    clean_api_key,
    fetch_models,
    provider_list,
)
from ..domain.teacher_clients import TeacherAPIError, normalize_endpoint
from ..infra import secrets
from ..infra.db import get_session
from ..models.tables import AppSetting, utcnow

router = APIRouter(prefix="/api/settings", tags=["settings"])

_TEACHER_KEY = "teacher"
_MAX_MODELS_CACHED = 2000  # 缓存上限（防异常超大响应撑爆配置行）


# ── 请求模型 ──


class TeacherSettingsInput(BaseModel):
    provider: str = ""
    base_url: str = ""
    model: str = ""
    api_key: str | None = None  # 只写：None/掩码 = 不修改；"" = 清除
    models: list[str] | None = None  # 最近一次拉取的列表缓存（可空 = 不修改）


class FetchModelsInput(BaseModel):
    base_url: str = ""
    api_key: str | None = None  # None/掩码 = 用已存全局 Key


# ── 读写 ──


def _load(session: Session) -> dict:
    row = session.get(AppSetting, _TEACHER_KEY)
    if row is None:
        return {}
    try:
        data = json.loads(row.value_json)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _teacher_dict(data: dict) -> dict:
    models = data.get("models")
    return {
        "provider": data.get("provider", ""),
        "base_url": data.get("base_url", ""),
        "model": data.get("model", ""),
        "models": models if isinstance(models, list) else [],
        "has_api_key": secrets.get_global_api_key() is not None,
    }


def _clean_models(raw: list[str] | None) -> list[str] | None:
    """模型列表清洗：去空去重保序、截断上限；None 透传（= 不修改）。"""
    if raw is None:
        return None
    out: list[str] = []
    seen: set[str] = set()
    for m in raw:
        s = str(m).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
        if len(out) >= _MAX_MODELS_CACHED:
            break
    return out


# ── 路由 ──


@router.get("/providers")
def list_providers() -> dict:
    return {"providers": provider_list()}


@router.get("/teacher")
def get_teacher(session: Session = Depends(get_session)) -> dict:
    return {"settings": _teacher_dict(_load(session))}


@router.put("/teacher")
def put_teacher(
    body: TeacherSettingsInput, session: Session = Depends(get_session)
) -> dict:
    provider = body.provider.strip()
    if provider and provider not in PROVIDER_CATALOG:
        raise HTTPException(status_code=422, detail="未知的供应商预设")
    base = body.base_url.strip()
    if not base and provider in PROVIDER_CATALOG:
        # 预设未填地址时回退预设默认端点（custom 无默认，允许留空稍后填）
        base = PROVIDER_CATALOG[provider].base_url
    base = normalize_endpoint(base)

    data = {
        "provider": provider,
        "base_url": base,
        "model": body.model.strip(),
        "models": _clean_models(body.models) if body.models is not None else _load(session).get("models", []),
    }
    row = session.get(AppSetting, _TEACHER_KEY)
    if row is None:
        row = AppSetting(key=_TEACHER_KEY, value_json="{}")
    row.value_json = json.dumps(data, ensure_ascii=False)
    row.updated_at = utcnow()
    session.add(row)
    session.commit()

    # Key 只写不读回：None/掩码 = 不修改；"" = 清除；其余 = 覆盖
    if body.api_key is not None:
        cleaned = clean_api_key(body.api_key)
        if cleaned:
            secrets.set_global_api_key(cleaned)
        elif body.api_key.strip() == "":
            secrets.delete_global_api_key()
    return {"settings": _teacher_dict(_load(session))}


@router.post("/teacher/fetch-models")
async def fetch_teacher_models(
    body: FetchModelsInput, session: Session = Depends(get_session)
) -> dict:
    """拉取模型列表（设置页「拉取模型」按钮）。

    base_url/api_key 留空时回退已保存配置与已存全局 Key（对齐 Memora
    「留空字段回退已保存配置」语义）。本端点只读不写——拉取结果由前端
    在用户点击「保存配置」时随 PUT 一并落盘。
    """
    data = _load(session)
    base = normalize_endpoint(body.base_url.strip()) or data.get("base_url", "")
    if not base:
        raise HTTPException(status_code=422, detail="请先填写端点地址")
    key = clean_api_key(body.api_key) or (secrets.get_global_api_key() or "")
    try:
        models = await fetch_models(base, key)
    except TeacherAPIError as e:
        # 连接类错误（超时/网络）→ 502；服务端明确拒绝 → 400
        code = 502 if (e.timeout or e.status_code is None) else 400
        raise HTTPException(status_code=code, detail=str(e)) from e
    return {"models": models}