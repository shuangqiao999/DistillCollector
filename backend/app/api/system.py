"""系统信息 — 数据目录、上限、运行模式（设置页展示与排障用）。"""
from __future__ import annotations

from fastapi import APIRouter

from .. import __version__
from ..config import config

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/info")
def system_info() -> dict:
    return {
        "version": __version__,
        "data_dir": str(config.data_dir),
        "uploads_dir": str(config.uploads_dir),
        "exports_dir": str(config.exports_dir),
        "desktop_mode": config.desktop_mode,
        "limits": {
            "max_file_mb": config.max_file_mb,
            "max_rows": config.max_rows,
            "max_prompt_chars": config.max_prompt_chars,
        },
    }