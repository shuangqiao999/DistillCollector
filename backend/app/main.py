"""DistillCollector 启动入口 — 设计书 §7.1 sidecar 生命周期。

桌面模式（DISTILL_HANDSHAKE 指向握手文件）：
  绑 127.0.0.1:0 随机端口 → 写握手文件 {port, pid, token} → 提供服务。
开发模式：
  固定 127.0.0.1:8710（Vite 代理目标），无握手文件、鉴权豁免。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading


def _read_stdin_handshake(timeout: float = 0.5) -> None:
    """读取 Rust 壳经 stdin 首行传入的 nonce 与 parent_pid（格式：`nonce parent_pid`）。

    开发模式无 stdin 数据时超时放弃（daemon 线程泄漏可接受）。
    """
    box: dict[str, str] = {}

    def _reader() -> None:
        try:
            box["line"] = sys.stdin.readline()
        except Exception:
            pass

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    t.join(timeout=timeout)
    line = box.get("line", "").strip()
    if not line:
        return
    from .config import config

    parts = line.split()
    if parts and parts[0]:
        config.nonce = parts[0]
    if len(parts) > 1 and parts[1].isdigit():
        config.parent_pid = int(parts[1])


def main() -> None:
    from .config import config
    from .infra.logging_setup import setup_file_logging

    setup_file_logging()
    _read_stdin_handshake()

    import uvicorn

    from .api import create_app

    app = create_app()
    handshake_path = config.handshake_path

    if handshake_path is not None:
        # 桌面模式：先绑端口拿到真实端口号，写握手文件后再服务（设计书 §7.1）
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((config.host, config.port))
            sock.listen(2048)
            actual_port = sock.getsockname()[1]
            payload = {
                "port": actual_port,
                "pid": os.getpid(),
                "token": app.state.auth_token,
            }
            handshake_path.write_text(json.dumps(payload), encoding="utf-8")
            try:
                # 不用 uvicorn.run(fd=…)：其 fd 路径硬编码 socket.AF_UNIX
                # （Windows Python 无此属性，uvicorn/server.py 的 fd 分支为
                # Unix 平台设计）。显式传入预绑定 socket——与 Gunicorn worker
                # 集成同路径，无端口重绑竞态。
                server = uvicorn.Server(uvicorn.Config(app, log_level="info"))
                server.run(sockets=[sock])
            finally:
                try:
                    handshake_path.unlink(missing_ok=True)
                except OSError:
                    pass
    else:
        # 开发模式固定 8710（Vite 代理目标；避开 Memora 的 8700）
        uvicorn.run(app, host=config.host, port=config.port or 8710, log_level="info")


if __name__ == "__main__":
    main()