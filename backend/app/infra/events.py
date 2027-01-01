"""进程内事件总线 — SSE 进度推送（设计书 §5.5 / §11）。

频道约定：import:{batch_id} / collect:{project_id} / export:{job_id}。
进度事件幂等可重放，慢消费者丢帧不阻塞生产者。
"""
from __future__ import annotations

import asyncio
from collections import defaultdict


class EventBus:
    def __init__(self) -> None:
        self._subs: dict[str, list[asyncio.Queue]] = defaultdict(list)

    def subscribe(self, channel: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._subs[channel].append(q)
        return q

    def unsubscribe(self, channel: str, q: asyncio.Queue) -> None:
        try:
            self._subs[channel].remove(q)
        except ValueError:
            pass

    def publish(self, channel: str, event: dict) -> None:
        for q in list(self._subs.get(channel, [])):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass  # 丢帧：进度事件可由轮询接口兜底

    def clear(self) -> None:
        self._subs.clear()


bus = EventBus()