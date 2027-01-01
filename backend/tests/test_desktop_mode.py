"""桌面模式（sidecar）集成测试 — 设计书 §7.1/§7.2。

以真实子进程运行 `python -m app.main`（DISTILL_HANDSHAKE + DISTILL_DESKTOP=1），
验证：握手文件契约 → token 鉴权（401/放行/nonce 一次性）→ 优雅停机（进程退出、端口释放）。
回归背景：uvicorn fd 路径在 Windows 硬编码 AF_UNIX 导致桌面模式启动即崩
（已改为显式传预绑定 socket，见 app/main.py）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]

NONCE = "test-nonce-0123456789abcdef"


def _wait_handshake(path: Path, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass  # 写入中途
        time.sleep(0.1)
    pytest.fail("30s 内未生成握手文件")


def _wait_health(client: httpx.Client, url: str, timeout: float = 30.0) -> None:
    # 握手文件先于 uvicorn 服务循环写入：探活可能短暂拒连，循环重试
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if client.get(url).status_code == 200:
                return
        except httpx.ConnectError:
            pass
        time.sleep(0.1)
    pytest.fail(f"30s 内后端未就绪: {url}")


def test_desktop_mode_handshake_auth_shutdown(tmp_path) -> None:
    hs_path = tmp_path / "handshake.json"
    env = {
        **os.environ,
        "DISTILL_DATA_DIR": str(tmp_path / "data"),
        "DISTILL_HANDSHAKE": str(hs_path),
        "DISTILL_DESKTOP": "1",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.main"],
        cwd=str(BACKEND_DIR),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert proc.stdin is not None
    # stdin 首行：nonce + parent_pid（设计书 §7.1）
    proc.stdin.write(f"{NONCE} {os.getpid()}\n".encode())
    proc.stdin.flush()
    proc.stdin.close()

    try:
        hs = _wait_handshake(hs_path)
        assert hs["pid"] > 0
        base = f"http://127.0.0.1:{hs['port']}"
        c = httpx.Client(timeout=10)
        _wait_health(c, f"{base}/health")

        # 健康检查免鉴权；其 pid 与握手文件一致（同一服务进程）
        health = c.get(f"{base}/health")
        assert health.status_code == 200
        assert health.json()["pid"] == hs["pid"]
        # 桌面模式强制鉴权：无 token → 401
        assert c.get(f"{base}/api/projects").status_code == 401

        # nonce 换 token：错 nonce 拒绝；正确一次性；重放拒绝
        assert c.post(f"{base}/api/auth/exchange", json={"nonce": "wrong"}).status_code == 401
        r = c.post(f"{base}/api/auth/exchange", json={"nonce": NONCE})
        assert r.status_code == 200
        token = r.json()["token"]
        assert token == hs["token"]  # 握手文件 token 与发放一致
        assert c.get(
            f"{base}/api/projects", headers={"Authorization": f"Bearer {token}"}
        ).status_code == 200
        assert c.post(f"{base}/api/auth/exchange", json={"nonce": NONCE}).status_code == 401

        # 优雅停机：200 → 进程退出（os._exit(0) 绕过 finally，握手文件由
        # 壳负责清理——正常退出路径 graceful_shutdown 删除、异常残留由
        # 壳启动时预删；见 src-tauri/src/sidecar.rs）
        r = c.post(f"{base}/api/shutdown", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        code = proc.wait(timeout=10)
        assert code == 0
        # 端口已释放：服务进程退出后无法再建立连接
        # （Windows 上对已关闭端口可能表现为拒连或 SYN 超时的连接超时，
        # 两者都视为已释放）
        deadline = time.time() + 5
        released = False
        while time.time() < deadline:
            try:
                httpx.get(f"{base}/health", timeout=1)
            except (httpx.ConnectError, httpx.TimeoutException):
                released = True
                break
            time.sleep(0.1)
        assert released, "停机后端口仍可连接"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
