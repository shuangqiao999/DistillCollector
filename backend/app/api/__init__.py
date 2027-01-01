"""FastAPI 应用装配 — 鉴权、健康检查、静态前端承载（设计书 §2/§7）。

部署形态（对齐 Memora 已验证方案，审查报告 §2.1）：
- 生产：后端同源承载前端 dist/ 并注入 window.__DISTILL_TOKEN__，无 CORS 问题；
  Rust 壳从握手文件拿到 port/token 后把主窗口导航到 http://127.0.0.1:{port}/。
- 开发：Vite 代理 /api → 127.0.0.1:8710，鉴权豁免（_auth_required()=False）。
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import secrets
import sys
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import __version__
from ..config import config
from ..infra.db import get_engine
from ..infra.tasks import runner
from ..services.collect_service import recover_interrupted
from ..services.import_service import recover_interrupted_batches
from . import projects, settings, system
from .collect import CollectServiceError, router as collect_router
from .exports import ExportServiceError, router as exports_router
from .imports import ImportServiceError, router as imports_router
from .qgen import QgenServiceError, router as qgen_router
from .usage import router as usage_router

logger = logging.getLogger("distill.api")


def _auth_required() -> bool:
    """桌面模式（Rust 壳设 DISTILL_DESKTOP=1）或 PyInstaller 冻结运行时强制鉴权；
    开发模式（uvicorn + vite 代理）豁免。动态读取，便于测试 monkeypatch。"""
    return config.desktop_mode or getattr(sys, "frozen", False)


# 鉴权豁免端点（精确匹配）：健康检查与 nonce 换 token 引导端点
_AUTH_EXEMPT = frozenset({"/health", "/api/auth/exchange"})


class _AuthMiddleware:
    """纯 ASGI Bearer token 鉴权中间件（设计书 §7.2/§10）。

    不用 BaseHTTPMiddleware：避免包装 StreamingResponse 影响 SSE 流。
    """

    def __init__(self, app, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            norm = path.rstrip("/") or "/"
            if (
                path.startswith("/api/")
                and norm not in _AUTH_EXEMPT
                and _auth_required()
            ):
                headers = {k.lower(): v for k, v in (scope.get("headers") or [])}
                auth = headers.get(b"authorization", b"").decode("latin-1")
                sent = auth[7:] if auth.lower().startswith("bearer ") else ""
                if not hmac.compare_digest(
                    sent.encode("utf-8"), self.token.encode("utf-8")
                ):
                    body = b'{"detail":"unauthorized local request"}'
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 401,
                            "headers": [
                                (b"content-type", b"application/json; charset=utf-8"),
                                (b"content-length", str(len(body)).encode()),
                            ],
                        }
                    )
                    await send({"type": "http.response.body", "body": body})
                    return
        await self.app(scope, receive, send)


class ExchangeRequest(BaseModel):
    nonce: str = ""


def _mount_static(app: FastAPI) -> None:
    """前端 dist 承载：注入 token 后返回 index.html，其余静态资源走 mount。"""
    from pathlib import Path

    candidates = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(Path(meipass) / "distill_web")
        candidates.append(Path(sys.executable).parent / "distill_web")
    candidates.append(config.project_root / "dist")
    dist = next((c for c in candidates if (c / "index.html").exists()), None)
    if dist is None:
        return

    index_html = (dist / "index.html").read_bytes().decode("utf-8")
    inject = (
        f'<script>window.__DISTILL_TOKEN__="{app.state.auth_token}";</script>'
    )
    head_m = re.search(r"<head[^>]*>", index_html)
    if head_m:
        index_html = index_html[: head_m.end()] + inject + index_html[head_m.end() :]
    else:
        index_html = inject + index_html

    @app.get("/")
    async def index() -> HTMLResponse:  # noqa: ANN202
        return HTMLResponse(index_html)

    app.mount("/", StaticFiles(directory=str(dist), html=True), name="static")
    logger.info("静态前端已挂载: %s", dist)


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        get_engine()  # 首次启动初始化 schema（设计书 §13）
        runner.attach(asyncio.get_running_loop())  # 后台任务进度回发
        # 重启恢复（设计书 §8.2）：running → pending，信息供前端提示
        app.state.recovery = recover_interrupted()
        # 审查第 2 轮 M5：中断遗留的 parsing 批次置 failed（否则永久卡死，
        # 且阻断同文件重新导入）
        try:
            batches_reset = recover_interrupted_batches()
        except Exception:  # noqa: BLE001 — 恢复失败不阻断启动
            logger.exception("批次启动恢复失败")
            batches_reset = 0
        if batches_reset:
            logger.info("启动恢复：%s 个 parsing 批次置为 failed", batches_reset)
            app.state.recovery = {**app.state.recovery, "batches_reset": batches_reset}
        yield
        runner.shutdown(wait=False)

    app = FastAPI(
        title="DistillCollector",
        version=__version__,
        description="蒸馏数据收集器：题集导入 → 教师模型收集 → 质量门禁 → JSONL 导出",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )

    # 本地 token（设计书 §7.2）：启动时随机生成、不落盘；前端由注入携带
    app.state.auth_token = secrets.token_urlsafe(32)
    # 先加鉴权、后加 CORS：CORS 成为最外层，OPTIONS 预检由其直接应答
    app.add_middleware(_AuthMiddleware, token=app.state.auth_token)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "tauri://localhost",
            "http://tauri.localhost",
        ],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(projects.router)
    app.include_router(settings.router)
    app.include_router(system.router)
    app.include_router(imports_router)
    app.include_router(collect_router)
    app.include_router(exports_router)
    app.include_router(qgen_router)
    app.include_router(usage_router)

    @app.exception_handler(ImportServiceError)
    async def _import_error_handler(_request, exc: ImportServiceError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
        )

    @app.exception_handler(CollectServiceError)
    async def _collect_error_handler(_request, exc: CollectServiceError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
        )

    @app.exception_handler(ExportServiceError)
    async def _export_error_handler(_request, exc: ExportServiceError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
        )

    @app.exception_handler(QgenServiceError)
    async def _qgen_error_handler(_request, exc: QgenServiceError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
        )

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "app": "distill-collector",
            "version": __version__,
            "pid": os.getpid(),
        }

    @app.post("/api/auth/exchange")
    def auth_exchange(req: ExchangeRequest) -> dict:
        """nonce 一次性换短期 token（设计书 §7.2）。

        开发模式（启动时无 nonce）直接发放 token，便于 vite 代理联调；
        启动时配置了 nonce 则只能换取一次，用后即毁（重放 401）。
        """
        if config.nonce is None:
            if getattr(app.state, "nonce_used", False):
                raise HTTPException(status_code=401, detail="nonce already used")
            return {"token": app.state.auth_token}
        if not hmac.compare_digest(
            req.nonce.encode("utf-8"), config.nonce.encode("utf-8")
        ):
            raise HTTPException(status_code=401, detail="nonce mismatch")
        config.nonce = None  # 一次性：用后即毁
        app.state.nonce_used = True
        return {"token": app.state.auth_token}

    @app.post("/api/shutdown")
    def shutdown() -> dict:
        """优雅停机（Rust 壳退出时调用；需鉴权）。"""
        threading.Timer(0.3, lambda: os._exit(0)).start()
        return {"ok": True}

    _mount_static(app)
    return app


app = create_app()