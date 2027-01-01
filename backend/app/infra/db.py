"""SQLite (WAL) 存储层 — 设计书 §2.1。

- WAL 模式 + busy_timeout：导入/收集/导出并发写同一库时减少锁冲突。
- foreign_keys=ON：级联删除在应用层显式执行（SQLite 不自动级联）。
- 单进程单 engine；测试通过 reset_engine() 切换数据目录。
"""
from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import event as sa_event
from sqlmodel import Session, SQLModel, create_engine

from ..config import config
from ..models import tables  # noqa: F401  确保建表元数据已注册


def _configure_conn(dbapi_conn: object, _record: object) -> None:
    cur = dbapi_conn.cursor()  # type: ignore[union-attr]
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


_engine: object | None = None


def get_engine():  # noqa: ANN201  SQLModel Engine
    global _engine
    if _engine is None:
        config.ensure_dirs()
        eng = create_engine(
            f"sqlite:///{config.db_path}",
            connect_args={"check_same_thread": False},
            echo=False,
        )
        sa_event.listen(eng, "connect", _configure_conn)
        SQLModel.metadata.create_all(eng)
        _engine = eng
    return _engine


def reset_engine() -> None:
    """测试专用：丢弃当前 engine（切换数据目录后重建）。"""
    global _engine
    if _engine is not None:
        _engine.dispose()  # type: ignore[union-attr]
        _engine = None


def get_session() -> Iterator[Session]:
    """FastAPI 依赖：每请求一个会话。"""
    with Session(get_engine()) as session:
        yield session