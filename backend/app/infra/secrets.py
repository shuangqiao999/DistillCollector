"""API Key 存储 — 设计书 §10：优先系统 keyring，降级本地文件。

- keyring 可用（Windows 凭据管理器 / macOS Keychain）→ 存系统密钥库。
- 不可用 → ~/.distill-collector/secrets.json（POSIX 下收紧为 0600）。
- UI/API 一律掩码展示，只写不读回明文（读仅供收集管线内部使用）。
"""
from __future__ import annotations

import json
import logging
import os

from ..config import config

logger = logging.getLogger("distill.secrets")

SERVICE = "DistillCollector"


def _username(project_id: int) -> str:
    return f"project-{project_id}"


def _load_file() -> dict:
    try:
        if config.secrets_path.exists():
            return json.loads(config.secrets_path.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("secrets.json 读取失败，按空处理")
    return {}


def _save_file(data: dict) -> None:
    config.ensure_dirs()
    config.secrets_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    try:
        os.chmod(config.secrets_path, 0o600)
    except OSError:
        pass  # Windows 无 POSIX 权限位，容忍


def _keyring():
    try:
        import keyring  # type: ignore

        return keyring
    except Exception:
        return None


def set_api_key(project_id: int, key: str) -> None:
    if not key:
        delete_api_key(project_id)
        return
    kr = _keyring()
    if kr is not None:
        try:
            kr.set_password(SERVICE, _username(project_id), key)
            return
        except Exception as e:
            logger.warning("keyring 写入失败，降级本地文件: %s", e)
    data = _load_file()
    data[str(project_id)] = key
    _save_file(data)


def get_api_key(project_id: int) -> str | None:
    kr = _keyring()
    if kr is not None:
        try:
            v = kr.get_password(SERVICE, _username(project_id))
            if v:
                return v
        except Exception:
            pass
    return _load_file().get(str(project_id))


def delete_api_key(project_id: int) -> None:
    kr = _keyring()
    if kr is not None:
        try:
            kr.delete_password(SERVICE, _username(project_id))
        except Exception:
            pass
    data = _load_file()
    if str(project_id) in data:
        del data[str(project_id)]
        _save_file(data)