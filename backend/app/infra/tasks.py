"""后台任务运行器 — 解析/入库等同步重任务在线程池执行，不阻塞事件循环。

进度回调经 call_soon_threadsafe 转回事件循环线程发布（EventBus 非线程安全）。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .events import bus

logger = logging.getLogger("distill.tasks")


class TaskRunner:
    def __init__(self, workers: int = 2) -> None:
        self._workers = workers
        # 池按需创建：shutdown 后可重建（支持测试/应用重启场景）
        self._pool: ThreadPoolExecutor | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # 进行中的后台协程（停机时取消）
        self._coro_tasks: set[Any] = set()

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _ensure_pool(self) -> ThreadPoolExecutor:
        if self._pool is None:
            self._pool = ThreadPoolExecutor(
                max_workers=self._workers, thread_name_prefix="distill-task"
            )
        return self._pool

    def submit(
        self, fn: Callable[..., Any], *args: Any, channel: str = "", **kwargs: Any
    ) -> None:
        """提交后台任务；fn 接收 publish 关键字回调（进度事件 dict）。"""

        def _run() -> None:
            if channel:

                def publish(event: dict) -> None:
                    self._publish(channel, event)

            else:

                def publish(event: dict) -> None:  # noqa: ARG202
                    return

            try:
                fn(*args, publish=publish, **kwargs)
            except Exception:
                logger.exception("后台任务失败: %s", getattr(fn, "__name__", fn))
                if channel:
                    self._publish(
                        channel,
                        {"type": "failed", "message": "内部错误，详见服务端日志"},
                    )

        self._ensure_pool().submit(_run)

    def submit_coro(
        self,
        make_coro: Callable[..., Any],
        channel: str = "",
    ) -> None:
        """提交后台协程（收集管线等异步任务）。

        make_coro 接收 publish 关键字回调，返回 awaitable。协程在 attach 的
        事件循环上执行（publish 可直接同线程调 bus.publish）。
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("TaskRunner 尚未 attach 事件循环")

        def publish(event: dict) -> None:
            if channel:
                bus.publish(channel, event)

        async def _wrap() -> None:
            try:
                await make_coro(publish)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("后台协程失败: %s", getattr(make_coro, "__name__", make_coro))
                if channel:
                    bus.publish(
                        channel,
                        {"type": "failed", "message": "内部错误，详见服务端日志"},
                    )

        future = asyncio.run_coroutine_threadsafe(_wrap(), loop)
        self._coro_tasks.add(future)
        future.add_done_callback(self._coro_tasks.discard)

    def _publish(self, channel: str, event: dict) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(bus.publish, channel, event)
        except RuntimeError:
            pass  # 循环已关闭（停机中）

    def shutdown(self, wait: bool = False) -> None:
        for fut in list(self._coro_tasks):
            fut.cancel()
        self._coro_tasks.clear()
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=True)


runner = TaskRunner()