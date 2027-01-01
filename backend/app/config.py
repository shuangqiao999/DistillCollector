"""全局配置 — 环境变量驱动。

设计书 §13：数据目录 ~/.distill-collector/（data.db + uploads/ + exports/ + logs/）。
设计书 §7.2：sidecar 绑 127.0.0.1，端口 0 = 随机（生产）；开发模式可用 DISTILL_PORT=8710 固定端口供 Vite 代理。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _default_data_dir() -> Path:
    return Path(
        os.environ.get("DISTILL_DATA_DIR", str(Path.home() / ".distill-collector"))
    )


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


@dataclass
class Config:
    """运行期配置单例（测试可 monkeypatch 字段）。"""

    # 仓库根（backend/app/config.py → 上两级）
    project_root: Path = field(
        default_factory=lambda: Path(__file__).resolve().parents[2]
    )

    # 数据目录（设计书 §13）
    data_dir: Path = field(default_factory=_default_data_dir)

    # 网络：仅回环（设计书 §10）；DISTILL_PORT=0 → 随机端口
    host: str = "127.0.0.1"
    port: int = field(default_factory=lambda: _int_env("DISTILL_PORT", 0))

    # sidecar 握手（设计书 §7.1/7.2）：
    # nonce 由 Rust 壳经 stdin 首行传入（也可用 DISTILL_NONCE 覆盖，便于测试）；
    # handshake_path 指向壳轮询的握手文件（{port, pid, token}）。
    nonce: str | None = field(
        default_factory=lambda: os.environ.get("DISTILL_NONCE") or None
    )
    parent_pid: int | None = None

    # 上限（设计书 §1.3：单文件默认 200MB / 50 万行，可配置）
    max_file_mb: int = field(
        default_factory=lambda: _int_env("DISTILL_MAX_FILE_MB", 200)
    )
    max_rows: int = field(default_factory=lambda: _int_env("DISTILL_MAX_ROWS", 500_000))
    max_prompt_chars: int = field(
        default_factory=lambda: _int_env("DISTILL_MAX_PROMPT_CHARS", 32_768)
    )
    # 预览样例行数（设计书 §5.2：前 20 条样例）
    preview_rows: int = 20

    # 收集管线（设计书 §8.2）
    collect_concurrency: int = field(
        default_factory=lambda: _int_env("DISTILL_COLLECT_CONCURRENCY", 8)
    )
    collect_max_retries: int = field(
        default_factory=lambda: _int_env("DISTILL_COLLECT_MAX_RETRIES", 3)
    )
    collect_request_timeout_s: float = field(
        default_factory=lambda: _float_env("DISTILL_COLLECT_TIMEOUT_S", 120.0)
    )
    # 0 = 不限速（QPS 限流机制始终可用，由收集请求参数开启）
    collect_qps: float = field(
        default_factory=lambda: _float_env("DISTILL_COLLECT_QPS", 0.0)
    )
    # 指数退避基数（秒）：第 n 次重试等待 base * 2^(n-1)
    collect_backoff_base_s: float = 1.0
    # CollectionAttempt 留存请求/响应 JSON 的字符上限（防 DB 膨胀）
    collect_raw_cap_chars: int = 65_536

    @property
    def handshake_path(self) -> Path | None:
        raw = os.environ.get("DISTILL_HANDSHAKE", "")
        return Path(raw) if raw else None

    @property
    def desktop_mode(self) -> bool:
        """桌面模式（Rust 壳拉起）：强制 Bearer token 鉴权。"""
        return os.environ.get("DISTILL_DESKTOP", "") == "1"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "data.db"

    @property
    def secrets_path(self) -> Path:
        return self.data_dir / "secrets.json"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.uploads_dir, self.exports_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)


config = Config()