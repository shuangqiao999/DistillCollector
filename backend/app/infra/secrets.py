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

# 全局教师模型 Key（设置页配置，跨项目复用；项目级 Key 优先）
GLOBAL_USERNAME = "teacher-global"
GLOBAL_FILE_KEY = "__global__"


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


def _set_entry(username: str, file_key: str, key: str) -> None:
    if not key:
        _delete_entry(username, file_key)
        return
    kr = _keyring()
    if kr is not None:
        try:
            kr.set_password(SERVICE, username, key)
            return
        except Exception as e:
            logger.warning("keyring 写入失败，降级本地文件: %s", e)
    data = _load_file()
    data[file_key] = key
    _save_file(data)


def _get_entry(username: str, file_key: str) -> str | None:
    kr = _keyring()
    if kr is not None:
        try:
            v = kr.get_password(SERVICE, username)
            if v:
                return v
        except Exception:
            pass
    return _load_file().get(file_key)


def _delete_entry(username: str, file_key: str) -> None:
    kr = _keyring()
    if kr is not None:
        try:
            kr.delete_password(SERVICE, username)
        except Exception:
            pass
    data = _load_file()
    if file_key in data:
        del data[file_key]
        _save_file(data)


def set_api_key(project_id: int, key: str) -> None:
    _set_entry(_username(project_id), str(project_id), key)


def get_api_key(project_id: int) -> str | None:
    return _get_entry(_username(project_id), str(project_id))


def delete_api_key(project_id: int) -> None:
    _delete_entry(_username(project_id), str(project_id))


# ── 全局教师模型 Key（设置页「教师模型配置」；收集管线在项目级 Key
# 缺省时回退使用，见 collect_service.start_collection）──


def set_global_api_key(key: str) -> None:
    _set_entry(GLOBAL_USERNAME, GLOBAL_FILE_KEY, key)


def get_global_api_key() -> str | None:
    return _get_entry(GLOBAL_USERNAME, GLOBAL_FILE_KEY)


def delete_global_api_key() -> None:
    _delete_entry(GLOBAL_USERNAME, GLOBAL_FILE_KEY)


# ── 全局裁判模型 Key（设置页「裁判模型配置」；导出评分门禁
# judge_source="global" 时优先使用，与教师 Key 分库隔离）──

JUDGE_USERNAME = "judge-global"
JUDGE_FILE_KEY = "__judge__"


def set_global_judge_key(key: str) -> None:
    _set_entry(JUDGE_USERNAME, JUDGE_FILE_KEY, key)


def get_global_judge_key() -> str | None:
    return _get_entry(JUDGE_USERNAME, JUDGE_FILE_KEY)


def delete_global_judge_key() -> None:
    _delete_entry(JUDGE_USERNAME, JUDGE_FILE_KEY)