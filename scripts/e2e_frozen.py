"""E2E 冒烟：对 PyInstaller 冻结后端跑全链路（设计书 §14 端到端）。

用法（仓库根，先完成 build_desktop.ps1 的前两步）：
    .venv\\Scripts\\python.exe scripts\\e2e_frozen.py [--exe backend\\dist\\distill-backend\\distill-backend.exe]

流程：
  1. 以桌面模式拉起冻结 exe（临时数据目录 + 握手文件 + stdin nonce）
  2. 鉴权验证：无 token 401 / nonce 一次性换 token / 错 nonce 拒绝
  3. 假教师服务器（OpenAI 兼容，回显 prompt 以覆盖 PII 链路；
     兼作裁判：识别评分 prompt 返回 rubric JSON，覆盖自评路径）
  4. 项目 → 导入 → 收集 → 复核 → 导出 → 产物校验（JSONL/manifest/PII）
  5. 评分门禁导出：阈值剔除 + 评分缓存复用（第二次导出零调用）
  6. POST /api/shutdown 优雅停机 → 进程退出验证
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

PASS = 0


def ok(msg: str) -> None:
    global PASS
    PASS += 1
    print(f"  [ok] {msg}")


def wait_until(fn, timeout=60.0, interval=0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v is not None:
            return v
        time.sleep(interval)
    raise SystemExit("TIMEOUT waiting")


# ── 假教师服务器（OpenAI 兼容；回显 prompt 便于 PII 验证）──

class FakeTeacher(BaseHTTPRequestHandler):
    """假教师（OpenAI 兼容）：普通 prompt 回显；评分 prompt 返回 rubric JSON。

    裁判识别：用户消息含「评分标准」→ 按题目内容打分（含「第二题」→ 3 分，
    其余 → 9 分），覆盖 auto 自评路径（未配置全局裁判 → 教师当裁判）。
    AI 出题识别：含「出题需求」→ 解析计划（围栏 JSON）；含「只输出 JSON
    数组」→ 返回 N 道唯一题目（覆盖自然语言出题全链路）。
    """

    qgen_calls = 0
    _lock = threading.Lock()

    def log_message(self, *args) -> None:  # 静默
        pass

    def do_POST(self) -> None:
        if not self.path.endswith("/chat/completions"):
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        # 取最后一条 user 消息回显 + 固定后缀
        text = ""
        for m in reversed(body.get("messages", [])):
            if m.get("role") == "user":
                text = m.get("content", "")
                break
        if "评分标准" in text:  # 裁判模式：返回严格 JSON 评分
            mq = re.search(r"【题目】\n(.*?)\n\n【教师解答】", text, re.S)
            q = mq.group(1) if mq else text
            score = 3 if "第二题" in q else 9
            content = json.dumps({"score": score, "reason": "e2e 裁判"})
        elif "出题需求" in text:  # AI 出题·阶段一：需求解析（围栏 JSON 容错）
            content = "```json\n" + json.dumps(
                {
                    "total": 3,
                    "subject": "E2E数学",
                    "style": "填空题",
                    "extra": "",
                    "topics": [{"name": "算术", "count": 3}],
                    "difficulty": {"易": 50, "中": 30, "难": 20},
                },
                ensure_ascii=False,
            ) + "\n```"
        elif "只输出 JSON 数组" in text:  # AI 出题·阶段二：分批出题
            with FakeTeacher._lock:
                FakeTeacher.qgen_calls += 1
                n_call = FakeTeacher.qgen_calls
            m = re.search(r"出 (\d+) 道题", text)
            n = int(m.group(1)) if m else 20
            content = json.dumps(
                [
                    {
                        "question": f"E2E生成题{n_call}-{i}：计算 {i}+{i}=?",
                        "difficulty": "易",
                        "topic": "算术",
                    }
                    for i in range(n)
                ],
                ensure_ascii=False,
            )
        else:
            content = f"回答：{text}（教师模拟）"
        payload = {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant",
                        "content": content}, "finish_reason": "stop"}],
            # usage 上报：验证 token 用量计量链路（参照 Memora v0.14.0）
            "usage": {
                "prompt_tokens": 11,
                "completion_tokens": 7,
                "total_tokens": 18,
                "completion_tokens_details": {"reasoning_tokens": 3},
            },
        }
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def start_fake_teacher() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeTeacher)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}/v1"


# ── 主流程 ──

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", default=str(
        Path(__file__).resolve().parents[1] / "backend" / "dist" / "distill-backend" / "distill-backend.exe"))
    args = ap.parse_args()
    exe = Path(args.exe)
    if not exe.is_file():
        print(f"未找到冻结后端：{exe}（先运行 build_desktop.ps1 前两步）")
        return 2

    data_dir = Path(tempfile.mkdtemp(prefix="distill-e2e-"))
    hs_path = data_dir / "handshake.json"
    nonce = "e2e-nonce-0123456789abcdef"

    env = {**os.environ,
           "DISTILL_DATA_DIR": str(data_dir),
           "DISTILL_HANDSHAKE": str(hs_path),
           "DISTILL_DESKTOP": "1"}

    print(f"E2E 数据目录: {data_dir}")
    proc = subprocess.Popen(
        [str(exe)], env=env, stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(exe.parent))
    # stdin 首行：nonce + parent_pid（设计书 §7.1）
    assert proc.stdin is not None
    proc.stdin.write(f"{nonce} {os.getpid()}\n".encode())
    proc.stdin.flush()
    proc.stdin.close()

    try:
        # 1) 握手文件 → port/token
        hs = wait_until(lambda: json.loads(hs_path.read_text(encoding="utf-8"))
                        if hs_path.exists() else None, timeout=60)
        port, token = hs["port"], hs["token"]
        ok(f"握手成功 port={port} pid={hs['pid']}")
        base = f"http://127.0.0.1:{port}"
        c = httpx.Client(timeout=30)

        # 2) 鉴权验证
        assert c.get(f"{base}/health").status_code == 200
        ok("GET /health 免鉴权")
        assert c.get(f"{base}/api/projects").status_code == 401
        ok("无 token 访问 API → 401")
        assert c.get(f"{base}/api/projects",
                     headers={"Authorization": f"Bearer {token}"}).status_code == 200
        ok("正确 token → 200")
        # 后续业务请求统一带 Bearer 头（桌面模式强制鉴权）
        c.headers["Authorization"] = f"Bearer {token}"
        r = c.post(f"{base}/api/auth/exchange", json={"nonce": "wrong"})
        assert r.status_code == 401
        ok("错误 nonce 换取 token → 401")
        r = c.post(f"{base}/api/auth/exchange", json={"nonce": nonce})
        assert r.status_code == 200 and r.json()["token"] == token
        ok("正确 nonce 一次性换取 token")
        r = c.post(f"{base}/api/auth/exchange", json={"nonce": nonce})
        assert r.status_code == 401
        ok("nonce 重放 → 401（用后即毁）")

        # 2b) 冻结前端承载：/ 返回注入 token 的 index.html，静态资源可达
        page = c.get(f"{base}/")
        assert page.status_code == 200
        assert "text/html" in page.headers.get("content-type", "")
        assert f'window.__DISTILL_TOKEN__="{token}"' in page.text
        assert 'id="root"' in page.text
        asset = next(iter(re.findall(r'/assets/[\w./-]+\.js', page.text)), None)
        assert asset, "index.html 未引用 JS 资源"
        ar = c.get(f"{base}{asset}")
        assert ar.status_code == 200 and len(ar.content) > 0
        ok("冻结前端承载：/ 注入 token + JS 资源可达")

        # 3) 假教师 + 全链路
        teacher, endpoint = start_fake_teacher()
        p = c.post(f"{base}/api/projects", json={
            "name": "e2e", "teacher_model": "fake", "teacher_endpoint": endpoint,
        }).json()["project"]
        pid = p["id"]

        content = "第一题\n第二题 联系 13812345678\n第三题\n".encode("utf-8")
        up = c.post(f"{base}/api/projects/{pid}/imports?filename=e2e.txt",
                    content=content,
                    headers={"Content-Type": "application/octet-stream"}).json()
        bid = up["id"]
        wait_until(lambda: (lambda b: b if b["status"] in ("preview", "failed") else None)(
            c.get(f"{base}/api/imports/{bid}").json()["batch"]))
        cm = c.post(f"{base}/api/imports/{bid}/commit", json={
            "mapping": {}, "dedup_policy": "skip",
            "error_policy": "record_and_continue"}).json()
        wait_until(lambda: (lambda b: b if b["status"] in ("committed", "failed") else None)(
            c.get(f"{base}/api/imports/{bid}").json()["batch"]))
        b = c.get(f"{base}/api/imports/{bid}").json()["batch"]
        assert b["status"] == "committed" and b["success_rows"] == 3, b
        ok(f"导入 committed（{b['success_rows']} 行）")

        c.post(f"{base}/api/projects/{pid}/collect", json={"concurrency": 2})
        cs = wait_until(lambda: (lambda s: s if not s["active"] else None)(
            c.get(f"{base}/api/projects/{pid}/collect/status").json()), timeout=120)
        assert cs["by_status"].get("completed") == 3, cs
        ok("收集完成 3/3")

        # Token 用量计量（参照 Memora v0.14.0）：3 次收集调用必记账，
        # 假教师固定上报 usage（prompt=11/次，reasoning=3/次）
        u = c.get(f"{base}/api/usage").json()
        sc = {s["scene"]: s for s in u["scenes"]}
        assert sc.get("collect", {}).get("calls") == 3, sc
        assert sc["collect"]["prompt_tokens"] == 33, sc
        assert sc["collect"]["reasoning_tokens"] == 9, sc
        ok("Token 用量计量：收集 3 次调用（prompt=33，思考=9）")

        recs = c.get(f"{base}/api/projects/{pid}/records",
                     params={"status": "completed"}).json()["records"]
        # 按内容选记录（不依赖列表顺序）：含手机号的记录必须通过复核，
        # 才能验证导出 PII 脱敏链路；另驳回一条验证门禁剔除。
        phone_id = next(r["id"] for r in recs if "13812345678" in r["prompt_preview"])
        other_id = next(r["id"] for r in recs if r["id"] != phone_id)
        c.patch(f"{base}/api/records/{phone_id}/review", json={"approved": True})
        c.patch(f"{base}/api/records/{other_id}/review", json={"approved": False})
        stats = c.get(f"{base}/api/projects/{pid}/review-stats").json()
        assert stats == {"approved": 1, "rejected": 1, "unreviewed": 1}, stats
        ok(f"复核标记 {stats}")

        job = c.post(f"{base}/api/projects/{pid}/exports", json={
            "min_response_chars": 1, "pii_policy": "mask"}).json()
        jid = job["id"]
        wait_until(lambda: (lambda j: j if j["status"] != "running" else None)(
            c.get(f"{base}/api/exports/{jid}").json()), timeout=60)
        job = c.get(f"{base}/api/exports/{jid}").json()
        assert job["status"] == "completed" and job["row_count"] == 2, job
        ok(f"导出 completed（{job['row_count']} 行，驳回剔除生效）")

        jl = c.get(f"{base}/api/exports/{jid}/files/distillation_dataset.jsonl").text
        lines = [json.loads(l) for l in jl.splitlines() if l.strip()]
        assert len(lines) == 2
        assert all(set(r.keys()) == {"messages"} for r in lines)
        assert "13812345678" not in jl and "[PHONE]" in jl
        ok("JSONL 格式与 PII mask 验证通过")
        manifest = c.get(f"{base}/api/exports/{jid}/files/manifest.json").json()
        assert manifest["total_rows"] == 2
        assert manifest["gates"]["pii"]["policy_hits"].get("phone", 0) >= 1
        ok(f"manifest 校验通过（rows={manifest['total_rows']}）")

        # 3b) 评分门禁导出（auto 自评：未配置全局裁判 → 教师模型当裁判）
        # 阈值 7：含「第二题」的记录被判 3 分剔除，其余 9 分保留 → 1 行
        job2 = c.post(f"{base}/api/projects/{pid}/exports", json={
            "min_response_chars": 1, "pii_policy": "mask", "score_min": 7,
        }).json()
        jid2 = job2["id"]
        wait_until(lambda: (lambda j: j if j["status"] != "running" else None)(
            c.get(f"{base}/api/exports/{jid2}").json()), timeout=60)
        job2 = c.get(f"{base}/api/exports/{jid2}").json()
        assert job2["status"] == "completed" and job2["row_count"] == 1, job2
        man2 = c.get(f"{base}/api/exports/{jid2}/files/manifest.json").json()
        sc = man2["scoring"]
        assert sc["enabled"] is True and sc["score_min"] == 7
        assert sc["judge_source"] == "teacher" and sc["self_judging"] is True
        assert sc["judged"] == 2 and sc["dropped"] == 1 and sc["failed"] == 0
        ok("评分门禁：阈值剔除生效（auto 自评路径，judged=2 dropped=1）")

        # 3c) 评分缓存复用：同裁判二次导出 → 零调用（judged=0，全命中缓存）
        job3 = c.post(f"{base}/api/projects/{pid}/exports", json={
            "min_response_chars": 1, "pii_policy": "mask", "score_min": 7,
        }).json()
        jid3 = job3["id"]
        wait_until(lambda: (lambda j: j if j["status"] != "running" else None)(
            c.get(f"{base}/api/exports/{jid3}").json()), timeout=60)
        job3 = c.get(f"{base}/api/exports/{jid3}").json()
        assert job3["status"] == "completed" and job3["row_count"] == 1, job3
        man3 = c.get(f"{base}/api/exports/{jid3}/files/manifest.json").json()
        sc3 = man3["scoring"]
        assert sc3["judged"] == 0 and sc3["cache_hits"] == 2, sc3
        ok("评分缓存复用：二次导出零裁判调用（cache_hits=2）")

        # 4) AI 出题生成（设计书 §5.8）：解析 → 生成 → 自动入库 → CSV 下载
        r = c.post(f"{base}/api/projects/{pid}/qgen/parse",
                   json={"request_text": "生成 3 道数学填空题"})
        assert r.status_code == 200, r.text
        plan = r.json()["plan"]
        assert plan["total"] == 3 and plan["subject"] == "E2E数学", plan
        ok("AI 出题：需求解析（围栏 JSON 容错 → 结构化计划）")

        r = c.post(f"{base}/api/projects/{pid}/qgen",
                   json={"request_text": "生成 3 道数学填空题",
                         "plan": plan, "auto_import": True})
        assert r.status_code == 202, r.text
        jid4 = r.json()["id"]
        job4 = wait_until(lambda: (lambda j: j if j["status"] != "running" else None)(
            c.get(f"{base}/api/qgen/{jid4}").json()), timeout=60)
        assert job4 is not None and job4["status"] == "completed", job4
        assert job4["generated"] == 3, job4
        assert job4["batch_id"], "自动入库未产生批次"
        ok("AI 出题：分批生成 + CSV 落盘（generated=3）")

        recs = c.get(f"{base}/api/projects/{pid}/records"
                     f"?batch_id={job4['batch_id']}&limit=10").json()
        assert recs["total"] == 3, recs
        assert all(r0["prompt_preview"].startswith("E2E生成题")
                   for r0 in recs["records"])
        ok("AI 出题：自动入库（3 条 pending 记录，走标准导入管线）")

        r = c.get(f"{base}/api/qgen/{jid4}/files/questions.csv")
        assert r.status_code == 200
        # utf-8-sig：BOM 保留在流中（Excel 直开不乱码），断言时剥掉
        assert r.text.lstrip("\ufeff").startswith(
            "question,difficulty,topic"
        ), r.text[:60]
        ok("AI 出题：CSV 下载（UTF-8 BOM 表头校验）")

        teacher.shutdown()

        # 4) 优雅停机
        r = c.post(f"{base}/api/shutdown",
                   headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        ok("POST /api/shutdown 已接受")
        try:
            code = proc.wait(timeout=10)
            ok(f"后端进程已退出（code={code}）")
        except subprocess.TimeoutExpired:
            print("  [!!] 后端 10s 内未退出")
            proc.kill()
            return 1
    finally:
        if proc.poll() is None:
            proc.kill()
        shutil.rmtree(data_dir, ignore_errors=True)

    print(f"\nE2E OK（{PASS} 项检查通过）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
