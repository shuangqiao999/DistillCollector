"""系统信息端点测试。"""
from __future__ import annotations


def test_system_info(env) -> None:
    res = env.client.get("/api/system/info")
    assert res.status_code == 200
    body = res.json()
    assert body["version"]
    assert body["data_dir"] == str(env.data_dir)
    assert body["limits"]["max_file_mb"] > 0
    assert body["limits"]["max_rows"] > 0
    assert body["desktop_mode"] is False