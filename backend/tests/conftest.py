"""pytest 公共夹具：每用例独立数据目录与全新 app。"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.config import config  # noqa: E402
from app.infra import db  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离环境：独立数据目录 + 全新 app + TestClient（含 lifespan）。"""
    monkeypatch.setattr(config, "data_dir", tmp_path)
    monkeypatch.setattr(config, "nonce", None)
    monkeypatch.delenv("DISTILL_DESKTOP", raising=False)
    db.reset_engine()

    from app.api import create_app

    app = create_app()
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, app=app, token=app.state.auth_token, data_dir=tmp_path
        )
    db.reset_engine()