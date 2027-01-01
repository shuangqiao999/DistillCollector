"""去重 — 设计书 §4.3。

- 项目内：UNIQUE(project_id, prompt_hash)（存储层兜底，见 models/tables.py）。
- 导入命中重复策略：skip（跳过）/ overwrite（覆盖）/ mark（保留并标记）。
- 文件级：file_hash 相同提示已导入（create 时拒绝）。
- 响应近似去重在导出门禁（S5）使用 normalize_text 归一化。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

DEDUP_POLICIES = ("skip", "overwrite", "mark")

_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[\W_]+", re.UNICODE)


def prompt_hash(text: str) -> str:
    """sha256(prompt_text)（设计书 §4.2）；调用方保证已 strip。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_hash_path(path: Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def normalize_text(text: str) -> str:
    """归一化（去空白/标点/大小写）——响应近似去重的基线（S5 门禁用）。"""
    lowered = text.lower()
    no_punct = _PUNCT_RE.sub("", lowered)
    return _WS_RE.sub("", no_punct)


def near_dup_hash(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()