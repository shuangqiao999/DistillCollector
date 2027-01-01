"""结构化 JSON 日志 — 设计书 §11（本地文件，轮转 2MB × 3）。"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

from ..config import config


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_file_logging() -> None:
    """文件日志先行（uvicorn 启动前的应用日志也能落盘）；失败不阻断启动。"""
    try:
        config.ensure_dirs()
        lg = logging.getLogger("distill")
        if not any(isinstance(h, RotatingFileHandler) for h in lg.handlers):
            handler = RotatingFileHandler(
                config.logs_dir / "distill.log",
                maxBytes=2 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            handler.setFormatter(JsonFormatter())
            lg.addHandler(handler)
        lg.setLevel(logging.INFO)
    except Exception:
        pass