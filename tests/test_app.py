#!/usr/bin/env python3
"""Automated regression tests for ZJU Study Planner (isolated in temp directories)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SERVER_PY = ROOT / "server.py"
HTML_PATH = ROOT / "ZJU学习规划看板.html"
BAT_PATH = ROOT / "启动学习看板.bat"
SH_PATH = ROOT / "start.sh"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def extract_token(html_text: str) -> str:
    m = re.search(r'<meta name="zju-token" content="([^"]+)"\s*/?>', html_text)
    if not m:
        raise AssertionError("zju-token meta tag missing from HTML")
    return m.group(1)


def wait_for_health(base_url: str, proc: subprocess.Popen[str], timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise AssertionError(f"Server exited early (rc={proc.returncode}): {out}\n{err}")
        try:
            with urllib.request.urlopen(base_url + "/api/health", timeout=0.5) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception:
            time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for {base_url}/api/health")


class TestOpenSourceHygiene(unittest.TestCase):
    def test_static_hygiene_and_line_endings(self) -> None:
        bat = BAT_PATH.read_bytes()
        bat.decode("ascii")
        self.assertFalse(bat.startswith(b"\xef\xbb\xbf"), "BOM not allowed in .bat")
        crlf_count = bat.count(b"\r\n")
        self.assertGreater(crlf_count, 0)
        self.assertEqual(crlf_count, bat.count(b"\n"), "启动学习看板.bat must use CRLF only")

        sh = SH_PATH.read_bytes()
        self.assertTrue(sh.startswith(b"#!/usr/bin/env bash\n"))
        self.assertEqual(sh.count(b"\r"), 0, "start.sh must use LF only")

        html = HTML_PATH.read_text(encoding="utf-8")
        self.assertFalse(re.search(r"\bsk-[A-Za-z0-9]{8,}", html), "API key leak in HTML")
        for forbidden in ("李松", "网安", "工程文化", "普化实验", "现代管理", "CTF", "智能体"):
            self.assertNotIn(forbidden, html, f"Personal preset leaked: {forbidden}")
        self.assertIn("const DEFAULT_TASKS = [];", html)
        self.assertIn("const DEFAULT_COURSES = [];", html)
        self.assertIn("const STORAGE_KEY = 'zju_study_planner_clean_v1';", html)
        self.assertIn("solveHomography", html)
        self.assertIn("applyDocScanFilter", html)
        self.assertIn("applyDocScanFilterAsync", html)
        self.assertIn('id="scanDialog"', html)
        self.assertIn('data-tab="snap"', html)
        self.assertIn('id="tab-snap"', html)
        self.assertIn('id="whatsNewDialog"', html)
        self.assertIn('id="releaseHistoryList"', html)
        changelog_path = ROOT / "CHANGELOG.md"
        self.assertTrue(changelog_path.is_file())
        srv = SERVER_PY.read_text(encoding="utf-8")
        m_ver = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', srv, re.M)
        self.assertIsNotNone(m_ver)
        ver = m_ver.group(1)
        changelog_text = changelog_path.read_text(encoding="utf-8")
        self.assertIn("## [Unreleased]", changelog_text)
        m_ch = re.search(r"^## \[v([^\]]+)\] - \d{4}-\d{2}-\d{2}$", changelog_text, re.M)
        self.assertIsNotNone(m_ch, "CHANGELOG.md missing released version heading ## [vX.Y.Z] - YYYY-MM-DD")
        self.assertEqual(m_ch.group(1), ver, "CHANGELOG top released version must match APP_VERSION")
        self.assertIn(f"当前版本：v{ver}", html)
        m_hist = re.search(r"const RELEASE_HISTORY\s*=\s*\[\s*\{\s*version:\s*'([^']+)'", html)
        self.assertIsNotNone(m_hist)
        self.assertEqual(m_hist.group(1), ver, "RELEASE_HISTORY top entry must match APP_VERSION")
        self.assertIn("id=\"scanMode\"", srv)
        self.assertIn("warpAndEnhance", srv)
        self.assertIn("call_openai_compat_stream", srv)
        self.assertIn('"/api/ai/snap-index"', srv)
        self.assertIn('"/api/ai/snap-grade-batch"', srv)

        node = shutil.which("node")
        if node:
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                f.write("\n".join(scripts))
                js_path = pathlib.Path(f.name)
            try:
                res = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)
            finally:
                js_path.unlink(missing_ok=True)

            m_mob = re.search(r'page = f"""<!DOCTYPE html>.*?<script>(.*?)</script></body></html>"""', srv, re.S)
            self.assertIsNotNone(m_mob)
            mob_js = m_mob.group(1).replace("{{", "{").replace("}}", "}")
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                f.write(mob_js)
                mob_path = pathlib.Path(f.name)
            try:
                res = subprocess.run([node, "--check", str(mob_path)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)
            finally:
                mob_path.unlink(missing_ok=True)


class TestServerAndApi(unittest.TestCase):
    def test_api_security_empty_state_and_crud(self) -> None:
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        with tempfile.TemporaryDirectory(prefix="zju_test_api_") as tmp:
            env = os.environ.copy()
            env["ZJU_DATA_DIR"] = tmp
            env["PYTHONUTF8"] = "1"
            proc = subprocess.Popen(
                [sys.executable, str(SERVER_PY), "--port", str(port), "--no-browser"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            try:
                health = wait_for_health(base, proc)
                self.assertTrue(health.get("ok"))
                self.assertFalse(health.get("hasAiKey"))

                html = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                token = extract_token(html)
                headers = {"Origin": base, "X-ZJU-Token": token, "Content-Type": "application/json"}

                with urllib.request.urlopen(base + "/favicon.ico", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    self.assertGreater(len(r.read()), 0)

                with urllib.request.urlopen(base + "/assets/katex/katex.min.css", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn(b".katex", r.read())

                # Path traversal protection
                for bad_path in ("/assets/../server.py", "/assets/%2e%2e/server.py"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(base + bad_path, timeout=3)
                    self.assertIn(ctx.exception.code, (403, 404))
                    ctx.exception.close()

                # CSRF protection: missing token / foreign Origin rejected with 403
                bad_req = urllib.request.Request(
                    base + "/api/state",
                    data=json.dumps({"state": {"terms": [], "tasks": [], "courses": [], "scores": []}}).encode("utf-8"),
                    headers={"Origin": base, "Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()

                foreign_req = urllib.request.Request(
                    base + "/api/state",
                    data=b"{}",
                    headers={**headers, "Origin": "https://evil.example"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(foreign_req, timeout=3)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()

                # Clean initial /api/state -> None
                st = json.loads(
                    urllib.request.urlopen(urllib.request.Request(base + "/api/state", headers=headers), timeout=3)
                    .read()
                    .decode("utf-8")
                )
                self.assertIsNone(st.get("state"))

                # Adaptive Planning: persist goals + scheduled/unscheduled tasks and validate malformed goals
                goal_state = {
                    "terms": [{"id": "t1", "name": "当前学期", "start": "2026-09-01", "end": "2027-01-31"}],
                    "courses": [],
                    "scores": [],
                    "goals": [{"id": "g1", "title": "课程论文", "dueDate": "2026-12-20", "reviewDate": "", "done": False}],
                    "tasks": [{
                        "id": "task_1", "title": "整理提纲", "week": "W1", "termId": "t1",
                        "goalId": "g1", "plannedDate": "", "unscheduled": True, "done": False,
                    }],
                }
                st_post = urllib.request.Request(
                    base + "/api/state",
                    data=json.dumps({"state": goal_state, "baseRevision": 0}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                st_saved = json.loads(urllib.request.urlopen(st_post, timeout=3).read().decode("utf-8"))
                self.assertTrue(st_saved.get("ok"))
                st_got = json.loads(
                    urllib.request.urlopen(urllib.request.Request(base + "/api/state", headers=headers), timeout=3)
                    .read()
                    .decode("utf-8")
                )
                self.assertEqual(st_got["state"]["goals"][0]["title"], "课程论文")
                self.assertTrue(st_got["state"]["tasks"][0]["unscheduled"])

                bad_goal_req = urllib.request.Request(
                    base + "/api/state",
                    data=json.dumps({"state": {**goal_state, "goals": [{"id": "g_bad"}]}, "baseRevision": 1}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_goal_req, timeout=3)
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()

                # Paper upload -> draft save -> draft cancel (DELETE)
                up_req = urllib.request.Request(
                    base + "/api/papers/upload",
                    data=json.dumps({"title": "测试卷", "subject": "calc", "durationMins": 60, "totalScore": 100, "textContent": "求导"}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                up_res = json.loads(urllib.request.urlopen(up_req, timeout=3).read().decode("utf-8"))
                pid = up_res["paper"]["id"]

                dr_req = urllib.request.Request(
                    base + "/api/drafts",
                    data=json.dumps({"paperId": pid, "draft": {"answers": {"q1": "2x"}, "updatedAt": 1}}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                self.assertTrue(json.loads(urllib.request.urlopen(dr_req, timeout=3).read().decode("utf-8"))["ok"])

                del_req = urllib.request.Request(base + "/api/drafts/" + pid, headers=headers, method="DELETE")
                self.assertTrue(json.loads(urllib.request.urlopen(del_req, timeout=3).read().decode("utf-8"))["ok"])

                drafts_after = json.loads(
                    urllib.request.urlopen(urllib.request.Request(base + "/api/drafts", headers=headers), timeout=3)
                    .read()
                    .decode("utf-8")
                )
                self.assertNotIn(pid, drafts_after.get("drafts", {}))

                # Mistake add -> topic merge/rename
                mk_req = urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({"action": "manual_add", "subject": "calc", "topic": "旧考点", "prompt": "测试题"}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                mk_res = json.loads(urllib.request.urlopen(mk_req, timeout=3).read().decode("utf-8"))
                mid = mk_res["mistakes"][0]["id"]

                rn_req = urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({"action": "rename_topic", "fromTopics": ["旧考点"], "toTopic": "新考点"}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                rn_res = json.loads(urllib.request.urlopen(rn_req, timeout=3).read().decode("utf-8"))
                renamed = [m for m in rn_res["mistakes"] if m["id"] == mid]
                self.assertEqual(renamed[0]["topic"], "新考点")

                # Clean shutdown
                sd_req = urllib.request.Request(base + "/api/shutdown", data=b"{}", headers=headers, method="POST")
                with urllib.request.urlopen(sd_req, timeout=3) as r:
                    self.assertEqual(r.status, 200)
                proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_relocatable_renamed_files(self) -> None:
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        with tempfile.TemporaryDirectory(prefix="zju_reloc_") as tmp:
            app_dir = pathlib.Path(tmp) / "测试 看板 (改名) & [副本]"
            app_dir.mkdir()
            renamed_py = app_dir / "后端服务 (2).py"
            renamed_html = app_dir / "我的看板 (3).html"
            renamed_ico = app_dir / "图标.ico"
            shutil.copy2(SERVER_PY, renamed_py)
            shutil.copy2(HTML_PATH, renamed_html)
            shutil.copy2(ROOT / "app.ico", renamed_ico)
            shutil.copytree(ROOT / "assets", app_dir / "assets")

            env = os.environ.copy()
            env["ZJU_DATA_DIR"] = str(app_dir / "data")
            env["PYTHONUTF8"] = "1"
            proc = subprocess.Popen(
                [sys.executable, str(renamed_py), "--port", str(port), "--no-browser"],
                cwd=str(app_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            try:
                wait_for_health(base, proc)
                html = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                token = extract_token(html)
                with urllib.request.urlopen(base + "/favicon.ico", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(len(r.read()), renamed_ico.stat().st_size)
                with urllib.request.urlopen(base + "/assets/katex/katex.min.css", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                sd_req = urllib.request.Request(
                    base + "/api/shutdown",
                    data=b"{}",
                    headers={"Origin": base, "X-ZJU-Token": token, "Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(sd_req, timeout=3).close()
                proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_streaming_ai_grade_sse(self) -> None:
        grading_obj = {
            "summary": "整体掌握良好",
            "weakPoints": ["微积分"],
            "items": [
                {
                    "qId": "q1",
                    "got": 18,
                    "full": 20,
                    "feedback": "步骤清晰，末尾符号略误",
                    "standardSolution": "2x",
                    "topic": "求导",
                    "steps": [],
                }
            ],
        }
        full_json = json.dumps(grading_obj, ensure_ascii=False)
        mid1 = len(full_json) // 3
        mid2 = (2 * len(full_json)) // 3
        chunks = [
            ("reasoning_content", "先核对求导步骤，"),
            ("reasoning_content", "最后检查常数项。"),
            ("content", full_json[:mid1]),
            ("content", full_json[mid1:mid2]),
            ("content", full_json[mid2:]),
        ]

        class MockOpenAISSE(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                _ = self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                for field, text in chunks:
                    payload = {"choices": [{"delta": {field: text}}]}
                    line = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                    self.wfile.write(line)
                    self.wfile.flush()
                    time.sleep(0.03)
                finish = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
                self.wfile.write(f"data: {json.dumps(finish)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockOpenAISSE)
        mock_port = int(mock_srv.server_address[1])
        mock_thread = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        mock_thread.start()

        port = free_port()
        base = f"http://127.0.0.1:{port}"
        try:
            with tempfile.TemporaryDirectory(prefix="zju_test_sse_") as tmp:
                env = os.environ.copy()
                env["ZJU_DATA_DIR"] = tmp
                env["PYTHONUTF8"] = "1"
                proc = subprocess.Popen(
                    [sys.executable, str(SERVER_PY), "--port", str(port), "--no-browser"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    env=env,
                )
                try:
                    wait_for_health(base, proc)
                    html = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                    token = extract_token(html)
                    headers = {"Origin": base, "X-ZJU-Token": token, "Content-Type": "application/json"}

                    cfg_req = urllib.request.Request(
                        base + "/api/config",
                        data=json.dumps(
                            {
                                "baseUrl": f"http://127.0.0.1:{mock_port}/v1",
                                "apiKey": "test-key",
                                "textModel": "mock-math",
                                "visionModel": "",
                            }
                        ).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    self.assertTrue(json.loads(urllib.request.urlopen(cfg_req, timeout=3).read().decode("utf-8"))["ok"])

                    paper = {
                        "id": "paper_sse_1",
                        "title": "流式批改测试卷",
                        "subject": "calc",
                        "totalScore": 20,
                        "prepared": True,
                        "sourceType": "text",
                        "questions": [{"id": "q1", "number": "1", "type": "math", "score": 20, "prompt": "求 x^2 导数"}],
                    }
                    attempt = {
                        "attemptId": "att_sse_1",
                        "paper": paper,
                        "answers": {"q1": {"text": "2x"}},
                        "answerSheetImages": [],
                        "submitted": True,
                        "gradeState": "submitted",
                        "updatedAt": int(time.time() * 1000),
                    }
                    att_req = urllib.request.Request(
                        base + "/api/attempts",
                        data=json.dumps({"attempt": attempt}).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    self.assertTrue(json.loads(urllib.request.urlopen(att_req, timeout=3).read().decode("utf-8"))["ok"])

                    grade_req = urllib.request.Request(
                        base + "/api/ai/grade",
                        data=json.dumps({"attemptId": "att_sse_1", "questions": [{"id": "q1"}], "stream": True}).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    events: list[tuple[str, dict]] = []
                    with urllib.request.urlopen(grade_req, timeout=10) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("text/event-stream", str(resp.headers.get("Content-Type", "")).lower())
                        cur_ev = ""
                        cur_data: list[str] = []
                        for raw_line in resp:
                            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                            if not line:
                                if cur_data:
                                    events.append((cur_ev or "message", json.loads("\n".join(cur_data))))
                                    cur_ev = ""
                                    cur_data = []
                                continue
                            if line.startswith("event:"):
                                cur_ev = line[6:].strip()
                            elif line.startswith("data:"):
                                cur_data.append(line[5:].strip())
                        if cur_data:
                            events.append((cur_ev or "message", json.loads("\n".join(cur_data))))

                    ev_names = [e for e, _ in events]
                    self.assertIn("start", ev_names)
                    self.assertIn("delta", ev_names)
                    self.assertIn("done", ev_names)
                    kinds = {d.get("kind") for e, d in events if e == "delta"}
                    self.assertIn("reasoning", kinds)
                    self.assertIn("content", kinds)
                    done_data = [d for e, d in events if e == "done"][-1]
                    self.assertTrue(done_data["ok"])
                    self.assertEqual(done_data["grading"]["totalScore"], 18.0)

                    got_att = json.loads(
                        urllib.request.urlopen(
                            urllib.request.Request(base + "/api/attempts/att_sse_1", headers=headers), timeout=3
                        )
                        .read()
                        .decode("utf-8")
                    )["attempt"]
                    self.assertEqual(got_att["gradeState"], "review")
                    self.assertEqual(got_att["grading"]["totalScore"], 18.0)

                    sd_req = urllib.request.Request(base + "/api/shutdown", data=b"{}", headers=headers, method="POST")
                    urllib.request.urlopen(sd_req, timeout=3).close()
                    proc.wait(timeout=5)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=3)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()

    def test_snap_grade_20plus_batch_pipeline(self) -> None:
        recorded_batches: list[dict] = []

        # Minimal valid 1x1 PNG bytes encoded with unique colors/headers isn't required; distinct valid PNG payloads via zlib
        import base64
        import struct
        import zlib

        def make_png_data_url(rgb: tuple[int, int, int]) -> str:
            raw_row = b"\x00" + bytes(rgb)
            compressed = zlib.compress(raw_row)
            def chunk(tag: bytes, payload: bytes) -> bytes:
                return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
            ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
            png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")
            return "data:image/png;base64," + base64.b64encode(png).decode("ascii")

        # 6 distinct answer pages and 4 distinct question pages
        ans_data_urls = [make_png_data_url((i * 30, 10, 200 - i * 20)) for i in range(6)]
        q_data_urls = [make_png_data_url((10, i * 40, 50 + i * 30)) for i in range(4)]

        index_items = []
        for idx in range(1, 23):
            ans_page = min(6, (idx - 1) // 4 + 1)
            ans_pages = [ans_page, ans_page + 1] if idx in (5, 12) and ans_page < 6 else [ans_page]
            q_page = min(4, (idx - 1) // 6 + 1)
            index_items.append({
                "qId": f"s{idx}",
                "number": str(idx),
                "answerPages": ans_pages,
                "questionPages": [q_page],
                "refPages": [],
                "isProof": idx % 3 == 0,
                "brief": f"第{idx}题证明与计算",
            })

        class MockSnapAiHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw_req = self.rfile.read(length).decode("utf-8", errors="replace")
                req_json = json.loads(raw_req or "{}")
                msgs = req_json.get("messages") or []
                last_content = msgs[-1].get("content") if msgs else ""
                if isinstance(last_content, list):
                    texts = "\n".join(p.get("text", "") for p in last_content if isinstance(p, dict) and p.get("type") == "text")
                    img_count = sum(1 for p in last_content if isinstance(p, dict) and p.get("type") == "image_url")
                else:
                    texts = str(last_content)
                    img_count = 0

                if "图片是纯色" in texts:
                    reply = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "RED"}}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(reply)
                    return

                if "阶段 1/2：快速建索引" in texts:
                    assert img_count == 10, f"Expected all 10 images in index step, got {img_count}"
                    out_obj = {"summaryHint": "共22题（含证明与计算）", "items": index_items}
                    reply = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out_obj, ensure_ascii=False)}}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(reply)
                    return

                # Stage 2 batch grading (streaming SSE)
                qids = re.findall(r"qId=(s\d+)", texts)
                recorded_batches.append({"qids": qids, "img_count": img_count, "has_correction": "学生补充纠偏说明" in texts})
                out_items = []
                for qid in qids:
                    n = int(qid[1:])
                    if "分母是2e" in texts and qid == "s6":
                        st = "correct"
                    elif n == 4 or n == 15:
                        st = "wrong"
                    elif n == 6:
                        st = "uncertain"
                    else:
                        st = "correct"
                    out_items.append({
                        "qId": qid,
                        "number": str(n),
                        "status": st,
                        "promptSummary": f"求证第{n}题极限与不等式成立" if st != "correct" else "",
                        "errorStep": "第2行未说明连续性前提" if st == "wrong" else "",
                        "feedback": "推导正确。" if st == "correct" else ("条件缺失" if st == "uncertain" else "逻辑有误，已指出错误步骤"),
                        "standardSolution": "" if st == "correct" else f"标准证明{n}：由拉格朗日中值定理可得。",
                        "topic": "中值定理" if st != "correct" else "",
                        "answerPages": [min(6, (n - 1) // 4 + 1)],
                        "questionPages": [min(4, (n - 1) // 6 + 1)],
                    })

                final_json = json.dumps({"items": out_items}, ensure_ascii=False)
                if not req_json.get("stream"):
                    reply = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": final_json}}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(reply)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                chunks = [
                    {"choices": [{"delta": {"reasoning_content": "逐步核对前提条件与推导步骤..."}}]},
                    {"choices": [{"delta": {"content": final_json[: len(final_json) // 2]}}]},
                    {"choices": [{"delta": {"content": final_json[len(final_json) // 2 :]}, "finish_reason": "stop"}]},
                ]
                for ch in chunks:
                    self.wfile.write(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        mock_port = free_port()
        mock_srv = ThreadingHTTPServer(("127.0.0.1", mock_port), MockSnapAiHandler)
        threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

        port = free_port()
        base = f"http://127.0.0.1:{port}"
        try:
            with tempfile.TemporaryDirectory(prefix="zju_test_snap_") as tmp:
                env = os.environ.copy()
                env["ZJU_DATA_DIR"] = tmp
                env["PYTHONUTF8"] = "1"
                proc = subprocess.Popen(
                    [sys.executable, str(SERVER_PY), "--port", str(port), "--no-browser"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    env=env,
                )
                try:
                    wait_for_health(base, proc)
                    html = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                    token = extract_token(html)
                    headers = {"Origin": base, "X-ZJU-Token": token, "Content-Type": "application/json"}

                    # Configure + pass vision model test
                    test_req = urllib.request.Request(
                        base + "/api/ai/test",
                        data=json.dumps({
                            "baseUrl": f"http://127.0.0.1:{mock_port}/v1",
                            "apiKey": "snap-test-key",
                            "textModel": "mock-vision",
                            "visionModel": "mock-vision",
                            "modality": "image",
                            "autoSave": True,
                        }).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    test_res = json.loads(urllib.request.urlopen(test_req, timeout=5).read().decode("utf-8"))
                    self.assertTrue(test_res["ok"])
                    self.assertTrue(test_res["visionTested"])

                    # Stage 1: /api/ai/snap-index
                    idx_req = urllib.request.Request(
                        base + "/api/ai/snap-index",
                        data=json.dumps({
                            "subject": "calc",
                            "courseName": "微积分",
                            "note": "中值定理22题",
                            "answerImages": ans_data_urls,
                            "questionImages": q_data_urls,
                            "refAnswerImages": [],
                        }).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    idx_res = json.loads(urllib.request.urlopen(idx_req, timeout=10).read().decode("utf-8"))
                    self.assertTrue(idx_res["ok"])
                    self.assertEqual(len(idx_res["items"]), 22)
                    norm_ans = idx_res["normalizedImages"]["answerImages"]
                    norm_qs = idx_res["normalizedImages"]["questionImages"]
                    self.assertEqual(len(norm_ans), 6)
                    self.assertEqual(len(norm_qs), 4)
                    self.assertTrue(all(u.startswith("/files/") for u in norm_ans + norm_qs))

                    # Stage 2: 6 streamed batches of size 4 (4+4+4+4+4+2 = 22)
                    all_graded: dict[str, dict] = {}
                    items = idx_res["items"]
                    for start in range(0, len(items), 4):
                        batch = items[start : start + 4]
                        b_req = urllib.request.Request(
                            base + "/api/ai/snap-grade-batch",
                            data=json.dumps({
                                "subject": "calc",
                                "batchItems": batch,
                                "answerImages": norm_ans,
                                "questionImages": norm_qs,
                                "refAnswerImages": [],
                                "stream": True,
                            }).encode("utf-8"),
                            headers=headers,
                            method="POST",
                        )
                        events: list[tuple[str, dict]] = []
                        with urllib.request.urlopen(b_req, timeout=10) as resp:
                            cur_ev, cur_data = "", []
                            for raw_line in resp:
                                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                                if not line:
                                    if cur_data:
                                        events.append((cur_ev or "message", json.loads("\n".join(cur_data))))
                                        cur_ev, cur_data = "", []
                                    continue
                                if line.startswith("event:"):
                                    cur_ev = line[6:].strip()
                                elif line.startswith("data:"):
                                    cur_data.append(line[5:].strip())
                        ev_names = [e for e, _ in events]
                        self.assertIn("start", ev_names)
                        self.assertIn("delta", ev_names)
                        self.assertIn("done", ev_names)
                        done_obj = [d for e, d in events if e == "done"][-1]
                        for graded in done_obj["items"]:
                            all_graded[graded["qId"]] = graded

                    self.assertEqual(len(all_graded), 22)
                    self.assertEqual(all_graded["s4"]["status"], "wrong")
                    self.assertEqual(all_graded["s6"]["status"], "uncertain")
                    self.assertEqual(all_graded["s15"]["status"], "wrong")
                    # Every batch must slice images instead of resending all 10 images!
                    self.assertEqual(len(recorded_batches), 6)
                    self.assertTrue(all(b["img_count"] < 10 for b in recorded_batches), recorded_batches)

                    # Correction re-grade for s6 -> flips uncertain -> correct
                    re_req = urllib.request.Request(
                        base + "/api/ai/snap-grade-batch",
                        data=json.dumps({
                            "subject": "calc",
                            "correctionNote": "第3步分母是2e不是e",
                            "batchItems": [items[5]],
                            "answerImages": norm_ans,
                            "questionImages": norm_qs,
                            "refAnswerImages": [],
                            "stream": False,
                        }).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    re_res = json.loads(urllib.request.urlopen(re_req, timeout=5).read().decode("utf-8"))
                    self.assertEqual(re_res["items"][0]["status"], "correct")

                    # Batch import wrong items (s4, s15) into Mistake Book
                    wrong_payload = [
                        {
                            "subject": "calc",
                            "topic": all_graded[qid]["topic"],
                            "paperTitle": "中值定理22题",
                            "prompt": all_graded[qid]["promptSummary"],
                            "feedback": all_graded[qid]["feedback"],
                            "standardSolution": all_graded[qid]["standardSolution"],
                            "images": [norm_ans[p - 1] for p in all_graded[qid]["answerPages"]],
                            "refImages": [norm_qs[p - 1] for p in all_graded[qid]["questionPages"]],
                            "questionType": "math",
                            "dueDate": "2026-12-01",
                        }
                        for qid in ("s4", "s15")
                    ]
                    imp_req = urllib.request.Request(
                        base + "/api/mistakes",
                        data=json.dumps({"items": wrong_payload}).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    imp_res = json.loads(urllib.request.urlopen(imp_req, timeout=5).read().decode("utf-8"))
                    self.assertEqual(imp_res["addedCount"], 2)
                    saved_m = imp_res["mistakes"]
                    self.assertEqual(len(saved_m), 2)
                    self.assertTrue(all(m.get("refImages") and m.get("images") and m.get("dueDate") == "2026-12-01" for m in saved_m))

                    sd_req = urllib.request.Request(base + "/api/shutdown", data=b"{}", headers=headers, method="POST")
                    urllib.request.urlopen(sd_req, timeout=3).close()
                    proc.wait(timeout=5)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=3)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()

    def test_mistake_book_v2_crud_batch_and_export(self) -> None:
        tiny_png = (
            "data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        with tempfile.TemporaryDirectory(prefix="zju_test_mb2_") as tmp:
            env = os.environ.copy()
            env["ZJU_DATA_DIR"] = tmp
            env["PYTHONUTF8"] = "1"
            proc = subprocess.Popen(
                [sys.executable, str(SERVER_PY), "--port", str(port), "--no-browser"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            try:
                wait_for_health(base, proc)
                html = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                self.assertIn('id="mistakeBatchBar"', html)
                self.assertIn('id="mistakeErrorFilter"', html)
                token = extract_token(html)
                headers = {"Origin": base, "X-ZJU-Token": token, "Content-Type": "application/json"}

                # 1. manual_add without images (plain math problem with errorType)
                r1 = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({
                        "action": "manual_add",
                        "subject": "calc",
                        "questionType": "math",
                        "topic": "洛必达法则",
                        "errorType": "公式/定理记错",
                        "paperTitle": "期中复习",
                        "prompt": r"求极限 $\lim_{x\to 0}\frac{\sin x - x}{x^3}$",
                        "standardSolution": r"使用泰勒展开可得 $-\frac{1}{6}$",
                        "note": "先检验 0/0 型再使用",
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertEqual(r1["addedCount"], 1)
                m1 = r1["mistakes"][0]
                self.assertEqual(m1["errorType"], "公式/定理记错")

                # 2. manual_add coding problem + bulk add with refImages + user answer images
                r2 = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({
                        "items": [{
                            "subject": "python",
                            "questionType": "code",
                            "topic": "列表切片",
                            "errorType": "自定义越界坑",
                            "paperTitle": "编程小测",
                            "prompt": "反转列表并去重",
                            "userAnswer": "def f(a):\n    return a.reverse()",
                            "standardSolution": "def f(a):\n    return list(dict.fromkeys(reversed(a)))",
                            "feedback": "reverse() 原地返回 None",
                            "note": "注意原地修改返回值",
                            "refImages": [tiny_png],
                            "images": [tiny_png],
                        }]
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertEqual(r2["addedCount"], 1)
                m2 = r2["mistakes"][0]
                self.assertEqual(m2["errorType"], "自定义越界坑")
                self.assertTrue(m2["refImages"][0].startswith("/files/"))
                self.assertTrue(m2["images"][0].startswith("/files/"))

                # 3. Full update (edit course, questionType, errorType, mastered, refImages)
                r3 = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({
                        "action": "update",
                        "id": m1["id"],
                        "topic": "泰勒展开",
                        "errorType": "概念不清",
                        "paperTitle": "高数一轮",
                        "mastered": True,
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                m1_u = next(x for x in r3["mistakes"] if x["id"] == m1["id"])
                self.assertEqual(m1_u["topic"], "泰勒展开")
                self.assertEqual(m1_u["errorType"], "概念不清")
                self.assertTrue(m1_u["mastered"])

                # 4. batch_update meta + mastered + visibility
                r4 = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({
                        "action": "batch_update",
                        "op": "mastered",
                        "ids": [m1["id"]],
                        "mastered": False,
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertFalse(next(x for x in r4["mistakes"] if x["id"] == m1["id"])["mastered"])

                r4b = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({
                        "action": "batch_update",
                        "op": "meta",
                        "ids": [m2["id"]],
                        "setTopic": True,
                        "topic": "列表与可变对象",
                        "setErrorType": True,
                        "errorType": "代码逻辑 Bug",
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                m2_b = next(x for x in r4b["mistakes"] if x["id"] == m2["id"])
                self.assertEqual(m2_b["topic"], "列表与可变对象")
                self.assertEqual(m2_b["errorType"], "代码逻辑 Bug")

                r4c = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({
                        "action": "batch_update",
                        "op": "visibility",
                        "ids": [m1["id"]],
                        "hidden": True,
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertTrue(next(x for x in r4c["mistakes"] if x["id"] == m1["id"])["hidden"])
                r4d = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({
                        "action": "batch_update",
                        "op": "visibility",
                        "ids": [m1["id"]],
                        "hidden": False,
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertFalse(next(x for x in r4d["mistakes"] if x["id"] == m1["id"])["hidden"])

                # 4e. Unknown non-empty action must return HTTP 400 with ok=False (never 200)
                bad_req = urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({"action": "unknown_future_op", "ids": [m1["id"]]}).encode("utf-8"),
                    headers=headers, method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx.exception.code, 400)
                bad_body = json.loads(ctx.exception.read().decode("utf-8"))
                ctx.exception.close()
                self.assertFalse(bad_body.get("ok", True))

                # 5. Export without images -> plain .md (practice mode puts solution in bottom appendix)
                exp_md_req = urllib.request.Request(
                    base + "/api/mistakes/export",
                    data=json.dumps({
                        "ids": [m1["id"]],
                        "subjectLabels": {"calc": "微积分(甲)I"},
                        "options": {
                            "mode": "practice",
                            "includeRefImages": True,
                            "includeSolution": True,
                            "includeFeedback": True,
                            "includeNote": True,
                            "includeUserAnswer": False,
                            "includeReviews": False,
                            "groupByChapter": True,
                        },
                        "title": "微积分导出测试",
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                )
                with urllib.request.urlopen(exp_md_req, timeout=3) as resp:
                    self.assertEqual(resp.headers.get("X-Export-Ext"), "md")
                    self.assertIn("text/markdown", resp.headers.get("Content-Type", ""))
                    md_txt = resp.read().decode("utf-8")
                    self.assertIn("## 微积分(甲)I", md_txt)
                    self.assertIn("### 泰勒展开", md_txt)
                    self.assertIn("错因：概念不清", md_txt)
                    self.assertIn("## 参考答案与复盘附录", md_txt)
                    sol_pos = md_txt.index("使用泰勒展开可得")
                    app_pos = md_txt.index("## 参考答案与复盘附录")
                    self.assertGreater(sol_pos, app_pos)

                # 6. Export WITH images (including userAnswer photo) -> auto .zip containing .md + images/
                exp_zip_req = urllib.request.Request(
                    base + "/api/mistakes/export",
                    data=json.dumps({
                        "ids": [m1["id"], m2["id"]],
                        "subjectLabels": {"calc": "微积分(甲)I", "python": "Python 程序设计"},
                        "options": {
                            "mode": "review",
                            "includeRefImages": True,
                            "includeSolution": True,
                            "includeFeedback": True,
                            "includeNote": True,
                            "includeUserAnswer": True,
                            "includeReviews": True,
                            "groupByChapter": True,
                        },
                        "title": "错题全集",
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                )
                with urllib.request.urlopen(exp_zip_req, timeout=3) as resp:
                    self.assertEqual(resp.headers.get("X-Export-Ext"), "zip")
                    self.assertIn("application/zip", resp.headers.get("Content-Type", ""))
                    zbytes = resp.read()
                with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
                    znames = zf.namelist()
                    self.assertIn("错题全集/错题本.md", znames)
                    self.assertTrue(any(n.startswith("错题全集/images/q02_ref_1.") for n in znames), znames)
                    self.assertTrue(any(n.startswith("错题全集/images/q02_ans_1.") for n in znames), znames)
                    zmd = zf.read("错题全集/错题本.md").decode("utf-8")
                    self.assertIn("```python", zmd)
                    self.assertIn("images/q02_ref_1.", zmd)
                    self.assertIn("images/q02_ans_1.", zmd)

                sd_req = urllib.request.Request(base + "/api/shutdown", data=b"{}", headers=headers, method="POST")
                urllib.request.urlopen(sd_req, timeout=3).close()
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_stale_server_auto_restarts_on_upgrade(self) -> None:
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        with tempfile.TemporaryDirectory(prefix="zju_test_upgrade_") as tmp:
            tmp_dir = pathlib.Path(tmp)
            shutil.copy2(HTML_PATH, tmp_dir / HTML_PATH.name)
            tmp_server = tmp_dir / "server.py"

            srv_text = SERVER_PY.read_text(encoding="utf-8")
            old_text = srv_text.replace('"serverHash": SERVER_FINGERPRINT,\n', "")
            self.assertNotEqual(srv_text, old_text)
            tmp_server.write_text(old_text, encoding="utf-8")

            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            proc_old = subprocess.Popen(
                [sys.executable, str(tmp_server), "--port", str(port), "--no-browser"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=str(tmp_dir),
                env=env,
            )
            proc_new = None
            proc_dup = None
            try:
                old_health = wait_for_health(base, proc_old)
                self.assertTrue(old_health.get("ok"))
                self.assertNotIn("serverHash", old_health)

                new_bytes = SERVER_PY.read_bytes()
                expected_hash = hashlib.sha256(new_bytes).hexdigest()[:16]
                tmp_server.write_bytes(new_bytes)

                proc_new = subprocess.Popen(
                    [sys.executable, str(tmp_server), "--port", str(port), "--no-browser"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    cwd=str(tmp_dir),
                    env=env,
                )
                self.assertEqual(proc_old.wait(timeout=8), 0)

                new_health = wait_for_health(base, proc_new)
                self.assertEqual(new_health.get("serverHash"), expected_hash)

                # Launching again with matching serverHash must reuse existing service without restarting it
                proc_dup = subprocess.Popen(
                    [sys.executable, str(tmp_server), "--port", str(port), "--no-browser"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    cwd=str(tmp_dir),
                    env=env,
                )
                self.assertEqual(proc_dup.wait(timeout=5), 0)
                self.assertIsNone(proc_new.poll())

                html = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                token = extract_token(html)
                sd_req = urllib.request.Request(
                    base + "/api/shutdown",
                    data=b"{}",
                    headers={"Origin": base, "X-ZJU-Token": token, "Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(sd_req, timeout=3).close()
                proc_new.wait(timeout=5)
            finally:
                for p in (proc_old, proc_new, proc_dup):
                    if p is None:
                        continue
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=3)
                    if p.stdout:
                        p.stdout.close()
                    if p.stderr:
                        p.stderr.close()

    def test_trash_purge_dual_ai_snap_history_and_zip_update(self) -> None:
        tiny_png = (
            "data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        seen_paths: dict[str, list[str]] = {"text": [], "vision": []}

        class MockTextAI(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0") or "0"))
                seen_paths["text"].append(self.path)
                payload = {"choices": [{"message": {"content": "OK"}}]}
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        class MockVisionAI(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0") or "0"))
                seen_paths["vision"].append(self.path)
                payload = {"choices": [{"message": {"content": "RED"}}]}
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        text_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockTextAI)
        vision_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockVisionAI)
        threading.Thread(target=text_srv.serve_forever, daemon=True).start()
        threading.Thread(target=vision_srv.serve_forever, daemon=True).start()

        port = free_port()
        base = f"http://127.0.0.1:{port}"
        with tempfile.TemporaryDirectory(prefix="zju_test_v120_") as tmp:
            app_dir = pathlib.Path(tmp) / "app"
            app_dir.mkdir()
            shutil.copy2(SERVER_PY, app_dir / "server.py")
            shutil.copy2(HTML_PATH, app_dir / HTML_PATH.name)
            data_dir = app_dir / "data"
            data_dir.mkdir()
            (data_dir / "keep_me.txt").write_text("user-secret-note", encoding="utf-8")

            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            proc = subprocess.Popen(
                [sys.executable, str(app_dir / "server.py"), "--port", str(port), "--no-browser"],
                cwd=str(app_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            try:
                health = wait_for_health(base, proc)
                m_app_ver = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', SERVER_PY.read_text(encoding="utf-8"), re.M)
                self.assertIsNotNone(m_app_ver)
                self.assertEqual(health.get("version"), m_app_ver.group(1))
                html = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                token = extract_token(html)
                headers = {"Origin": base, "X-ZJU-Token": token, "Content-Type": "application/json"}

                # 1. Dual AI provider test (text -> MockTextAI, image -> MockVisionAI)
                t_text = urllib.request.Request(
                    base + "/api/ai/test",
                    data=json.dumps({
                        "baseUrl": f"http://127.0.0.1:{text_srv.server_address[1]}/v1",
                        "apiKey": "k-text",
                        "textModel": "deepseek-flash",
                        "visionBaseUrl": f"http://127.0.0.1:{vision_srv.server_address[1]}/v1",
                        "visionApiKey": "k-vision",
                        "visionModel": "qwen-vl-plus",
                        "modality": "text",
                        "autoSave": True,
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                )
                self.assertTrue(json.loads(urllib.request.urlopen(t_text, timeout=3).read().decode("utf-8"))["ok"])

                t_img = urllib.request.Request(
                    base + "/api/ai/test",
                    data=json.dumps({
                        "baseUrl": f"http://127.0.0.1:{text_srv.server_address[1]}/v1",
                        "apiKey": "__KEEP__",
                        "textModel": "deepseek-flash",
                        "visionBaseUrl": f"http://127.0.0.1:{vision_srv.server_address[1]}/v1",
                        "visionApiKey": "__KEEP__",
                        "visionModel": "qwen-vl-plus",
                        "modality": "image",
                        "autoSave": True,
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                )
                res_img = json.loads(urllib.request.urlopen(t_img, timeout=3).read().decode("utf-8"))
                self.assertTrue(res_img["textTested"])
                self.assertTrue(res_img["visionTested"])
                self.assertEqual(len(seen_paths["text"]), 1)
                self.assertEqual(len(seen_paths["vision"]), 1)

                # 2. Mistake Trash -> Restore -> Purge (cleaning up orphan image file)
                m_res = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({
                        "action": "manual_add",
                        "subject": "calc",
                        "topic": "回收站测试",
                        "prompt": "测试彻底删除图片回收",
                        "refImages": [tiny_png],
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                m_id = m_res["mistakes"][0]["id"]
                m_img_name = pathlib.Path(m_res["mistakes"][0]["refImages"][0]).name
                self.assertTrue((data_dir / "files" / m_img_name).is_file())

                json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({"action": "batch_update", "op": "visibility", "ids": [m_id], "hidden": True}).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                purge_res = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/mistakes",
                    data=json.dumps({"action": "batch_update", "op": "purge", "ids": [m_id]}).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertEqual(purge_res["updatedCount"], 1)
                self.assertFalse(any(x["id"] == m_id for x in purge_res["mistakes"]))
                self.assertFalse((data_dir / "files" / m_img_name).exists())

                # 3. Snap History CRUD & /api/cleanup image retention
                sh_res = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/snap/history",
                    data=json.dumps({
                        "subject": "calc",
                        "note": "第一次拍照批改",
                        "answerImages": [tiny_png],
                        "items": [{"qId": "s1", "number": "1"}],
                        "results": {"s1": {"status": "wrong", "topic": "中值定理"}},
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                sh_id = sh_res["entry"]["id"]
                sh_img = pathlib.Path(sh_res["entry"]["answerImages"][0]).name
                self.assertTrue((data_dir / "files" / sh_img).is_file())

                # Run cleanup -> must preserve snap history referenced file
                cl_res = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/cleanup", data=b"{}", headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertTrue(cl_res["ok"])
                self.assertTrue((data_dir / "files" / sh_img).is_file())

                del_sh = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/snap/history/" + sh_id, headers=headers, method="DELETE",
                ), timeout=3).read().decode("utf-8"))
                self.assertEqual(len(del_sh["history"]), 0)

                # 4. Update via ZIP (must protect data/, skip zip's data/, update code files)
                upd_buf = io.BytesIO()
                with zipfile.ZipFile(upd_buf, "w") as zf:
                    zf.writestr("ZJU学习规划看板/server.py", SERVER_PY.read_text(encoding="utf-8") + "\n# updated-marker\n")
                    zf.writestr("ZJU学习规划看板/ZJU学习规划看板.html", HTML_PATH.read_text(encoding="utf-8"))
                    zf.writestr("ZJU学习规划看板/README.md", "# Updated README\n")
                    zf.writestr("ZJU学习规划看板/data/keep_me.txt", "SHOULD_NEVER_OVERWRITE")
                upd_req = urllib.request.Request(
                    base + "/api/update/apply-zip?no_restart=1",
                    data=upd_buf.getvalue(),
                    headers={"Origin": base, "X-ZJU-Token": token, "Content-Type": "application/zip"},
                    method="POST",
                )
                upd_res = json.loads(urllib.request.urlopen(upd_req, timeout=5).read().decode("utf-8"))
                self.assertTrue(upd_res["ok"])
                self.assertEqual((data_dir / "keep_me.txt").read_text(encoding="utf-8"), "user-secret-note")
                self.assertIn("# updated-marker", (app_dir / "server.py").read_text(encoding="utf-8"))
                self.assertEqual((app_dir / "README.md").read_text(encoding="utf-8"), "# Updated README\n")

                # 5. scripts/sync_app.py isolated sync test (preserves target data/)
                sync_target = pathlib.Path(tmp) / "sync_target"
                sync_target.mkdir()
                (sync_target / "data").mkdir()
                (sync_target / "data" / "planner_state.json").write_text('{"keep":true}', encoding="utf-8")
                subprocess.run(
                    [sys.executable, str(ROOT / "scripts" / "sync_app.py"), "--target", str(sync_target)],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual((sync_target / "data" / "planner_state.json").read_text(encoding="utf-8"), '{"keep":true}')
                self.assertTrue((sync_target / "server.py").is_file())
                self.assertTrue((sync_target / HTML_PATH.name).is_file())

                sd_req = urllib.request.Request(base + "/api/shutdown", data=b"{}", headers=headers, method="POST")
                urllib.request.urlopen(sd_req, timeout=3).close()
                proc.wait(timeout=5)
            finally:
                text_srv.shutdown()
                text_srv.server_close()
                vision_srv.shutdown()
                vision_srv.server_close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_check_github_update_variants(self) -> None:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        import server

        class DummyResp:
            def __init__(self, payload: dict) -> None:
                self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self) -> "DummyResp":
                return self

            def __exit__(self, *args: object) -> None:
                self._buf.close()

        # 1. HTTP 200 with newer version & zip asset
        ok_payload = {
            "tag_name": "v9.9.9",
            "html_url": "https://github.com/moren214/zju-planning-assistant/releases/tag/v9.9.9",
            "published_at": "2026-12-08T00:00:00Z",
            "body": "notes",
            "assets": [{"name": "ZJU-Study-Planner-v9.9.9.zip", "browser_download_url": "https://example.com/v9.9.9.zip"}],
        }
        with mock.patch("urllib.request.urlopen", return_value=DummyResp(ok_payload)):
            res = server.check_github_update(timeout=2.0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["hasUpdate"])
        self.assertEqual(res["zipName"], "ZJU-Study-Planner-v9.9.9.zip")
        self.assertEqual(res["zipDownloadUrl"], "https://example.com/v9.9.9.zip")

        # 2. HTTP 404 -> noRelease
        err404 = urllib.error.HTTPError("https://api.github.com/", 404, "Not Found", Message(), io.BytesIO(b"{}"))
        with mock.patch("urllib.request.urlopen", side_effect=err404):
            res404 = server.check_github_update(timeout=2.0)
        self.assertTrue(res404["ok"])
        self.assertTrue(res404["noRelease"])

        # 3. HTTP 403 rate limit -> friendly rateLimited response with reset minutes
        hdrs = Message()
        hdrs["X-RateLimit-Reset"] = str(int(time.time()) + 600)
        err403 = urllib.error.HTTPError("https://api.github.com/", 403, "rate limit exceeded", hdrs, io.BytesIO(b"{}"))
        with mock.patch("urllib.request.urlopen", side_effect=err403):
            res403 = server.check_github_update(timeout=2.0)
        self.assertTrue(res403["ok"])
        self.assertTrue(res403["rateLimited"])
        self.assertGreaterEqual(res403["retryAfterMinutes"], 1)
        self.assertIn("/releases", res403["releaseUrl"])

        # 4. URLError, TimeoutError, and invalid JSON -> networkError fallback
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timed out")):
            res_net = server.check_github_update(timeout=2.0)
        self.assertTrue(res_net["ok"])
        self.assertTrue(res_net["networkError"])
        self.assertIn("/releases", res_net["releaseUrl"])

        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("read timed out")):
            res_to = server.check_github_update(timeout=2.0)
        self.assertTrue(res_to["ok"])
        self.assertTrue(res_to["networkError"])

        class HtmlResp:
            def __init__(self) -> None:
                self._buf = io.BytesIO(b"<html>portal</html>")

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self) -> "HtmlResp":
                return self

            def __exit__(self, *args: object) -> None:
                self._buf.close()

        with mock.patch("urllib.request.urlopen", return_value=HtmlResp()):
            res_json = server.check_github_update(timeout=2.0)
        self.assertTrue(res_json["ok"])
        self.assertTrue(res_json["networkError"])

    def test_regression_fixes_backup_grade_extras_ai_isolation_and_release_perms(self) -> None:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        import build_release

        seen_auth_headers: list[str] = []

        class MockAiHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                seen_auth_headers.append(str(self.headers.get("Authorization") or ""))
                body = json.dumps({"data": [{"id": "local-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = json.loads(self.rfile.read(length).decode("utf-8"))
                out = {
                    "choices": [{
                        "message": {
                            "content": json.dumps({
                                "summary": "单题重批通过",
                                "weakPoints": [],
                                "items": [{
                                    "qId": "q1",
                                    "got": 10,
                                    "full": 10,
                                    "status": "correct",
                                    "feedback": "完全正确",
                                    "standardSolution": "sol",
                                    "topic": "极限定理",
                                    "errorType": "",
                                    "steps": [],
                                    "isMistake": False,
                                }],
                            }, ensure_ascii=False)
                        }
                    }]
                }
                body = json.dumps(out).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        ai_port = free_port()
        ai_srv = ThreadingHTTPServer(("127.0.0.1", ai_port), MockAiHandler)
        threading.Thread(target=ai_srv.serve_forever, daemon=True).start()

        with tempfile.TemporaryDirectory(prefix="zju_test_reg_") as tmp:
            app_dir = pathlib.Path(tmp) / "app"
            data_dir = app_dir / "data"
            app_dir.mkdir(parents=True, exist_ok=True)
            data_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SERVER_PY, app_dir / "server.py")
            shutil.copy2(HTML_PATH, app_dir / HTML_PATH.name)
            shutil.copytree(ROOT / "assets", app_dir / "assets")

            # Launch python with sys.stdout/stderr replaced via ensure_std_streams behavior?
            # Verify via real subprocess first, plus direct restore_backup with server.log open.
            port = free_port()
            base = f"http://127.0.0.1:{port}"
            env = {**os.environ, "PYTHONUTF8": "1"}
            proc = subprocess.Popen(
                [sys.executable, str(app_dir / "server.py"), "--port", str(port), "--no-browser"],
                cwd=str(app_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            try:
                wait_for_health(base, proc)
                html = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                token = extract_token(html)
                headers = {"Origin": base, "X-ZJU-Token": token, "Content-Type": "application/json"}

                # 1. Dual AI key isolation: save remote key, then clear on visionBaseUrl change & no leak to local /api/ai/models
                json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/config",
                    data=json.dumps({
                        "baseUrl": "https://api.example-remote-a.com/v1",
                        "apiKey": "secret-remote-key-1234",
                        "textModel": "deepseek-flash",
                        "visionBaseUrl": "https://vision-a.example.com/v1",
                        "visionApiKey": "secret-vision-key-5678",
                        "visionModel": "vl-1",
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))

                cfg_vchg = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/config",
                    data=json.dumps({
                        "baseUrl": "https://api.example-remote-a.com/v1",
                        "apiKey": "__KEEP__",
                        "textModel": "deepseek-flash",
                        "visionBaseUrl": "https://vision-b.example.com/v1",
                        "visionModel": "vl-2",
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertFalse(cfg_vchg["hasVisionKey"])

                seen_auth_headers.clear()
                models_res = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/ai/models",
                    data=json.dumps({"target": "text", "baseUrl": f"http://127.0.0.1:{ai_port}/v1", "apiKey": ""}).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertEqual(models_res["models"], ["local-model"])
                self.assertEqual(seen_auth_headers[-1], "")

                # 2. /api/papers/upload saves extraFiles as list of dicts
                up_res = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/papers/upload",
                    data=json.dumps({
                        "title": "C语言数据文件测试卷",
                        "subject": "c_prog",
                        "courseKind": "c",
                        "totalScore": 20,
                        "durationMins": 60,
                        "questions": [
                            {
                                "prompt": "读 input.txt",
                                "score": 10,
                                "type": "code",
                                "language": "c",
                                "extraFiles": [{"name": "input.txt", "content": "42"}],
                            },
                            {
                                "prompt": "第2题",
                                "score": 10,
                                "type": "code",
                                "language": "c",
                            },
                        ],
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                paper = up_res["paper"]
                self.assertEqual(paper["questions"][0]["extraFiles"], [{"name": "input.txt", "content": "42"}])

                # 3. Single-question re-grade (onlyQuestionIds) on 2-question paper succeeds
                json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/config",
                    data=json.dumps({
                        "baseUrl": f"http://127.0.0.1:{ai_port}/v1",
                        "apiKey": "",
                        "textModel": "local-model",
                        "visionModel": "",
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                aid = "att_subset_1"
                json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/attempts",
                    data=json.dumps({
                        "attempt": {
                            "attemptId": aid,
                            "updatedAt": int(time.time() * 1000),
                            "paper": paper,
                            "answers": {"q1": {"text": "int main(){return 0;}"}, "q2": {"text": ""}},
                            "grading": {
                                "totalScore": 0, "maxScore": 20, "hasPending": True,
                                "items": [
                                    {"qId": "q1", "got": 0, "full": 10, "status": "wrong"},
                                    {"qId": "q2", "got": 0, "full": 10, "status": "wrong"},
                                ],
                            },
                        }
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                grade_res = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/ai/grade",
                    data=json.dumps({
                        "attemptId": aid,
                        "onlyQuestionIds": ["q1"],
                        "questions": [paper["questions"][0]],
                    }).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=5).read().decode("utf-8"))
                self.assertTrue(grade_res["ok"])
                self.assertEqual(grade_res["grading"]["totalScore"], 10.0)
                self.assertEqual(grade_res["grading"]["maxScore"], 20.0)

                # 4. JSON backup preserves snapHistory & cleanup purges hidden paper drafts
                json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/snap/history",
                    data=json.dumps({"subject": "calc", "note": "bak_test", "items": [{"qId": "1", "number": "1"}], "results": {"1": {"status": "correct"}}}).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                bk = json.loads(urllib.request.urlopen(urllib.request.Request(base + "/api/backup", headers={"X-ZJU-Token": token}), timeout=3).read().decode("utf-8"))
                self.assertEqual(len((bk.get("backup") or {}).get("snapHistory") or []), 1)

                pid = paper["id"]
                json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/drafts",
                    data=json.dumps({"paperId": pid, "draft": {"paper": paper, "updatedAt": int(time.time() * 1000), "answers": {}}}).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/papers/visibility",
                    data=json.dumps({"paperId": pid, "hidden": True}).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/cleanup", data=b"{}", headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                drafts_after = json.loads(urllib.request.urlopen(urllib.request.Request(base + "/api/drafts", headers={"X-ZJU-Token": token}), timeout=3).read().decode("utf-8"))
                self.assertNotIn(pid, drafts_after.get("drafts") or {})

                sd_req = urllib.request.Request(base + "/api/shutdown", data=b"{}", headers=headers, method="POST")
                urllib.request.urlopen(sd_req, timeout=3).close()
                proc.wait(timeout=5)
            finally:
                ai_srv.shutdown()
                ai_srv.server_close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            # 5. Direct restore_backup test while simulated pythonw server.log handle is held
            import server as srv_mod
            orig_data, orig_files = srv_mod.DATA_DIR, srv_mod.FILES_DIR
            orig_paths = (srv_mod.CONFIG_PATH, srv_mod.STATE_PATH, srv_mod.DRAFTS_PATH, srv_mod.ATTEMPTS_PATH, srv_mod.MISTAKES_PATH, srv_mod.PAPERS_DIR, srv_mod.SNAP_HISTORY_PATH, srv_mod.AUTO_BACKUPS_DIR)
            orig_std = (sys.stdout, sys.stderr, srv_mod._STD_LOG_FILE, list(srv_mod._STD_LOG_STREAMS))
            try:
                srv_mod.DATA_DIR = data_dir
                srv_mod.FILES_DIR = data_dir / "files"
                srv_mod.CONFIG_PATH = data_dir / "ai_config.json"
                srv_mod.STATE_PATH = data_dir / "planner_state.json"
                srv_mod.DRAFTS_PATH = data_dir / "drafts.json"
                srv_mod.ATTEMPTS_PATH = data_dir / "attempts.json"
                srv_mod.MISTAKES_PATH = data_dir / "mistakes.json"
                srv_mod.PAPERS_DIR = data_dir / "papers"
                srv_mod.SNAP_HISTORY_PATH = data_dir / "snap_history.json"
                srv_mod.AUTO_BACKUPS_DIR = data_dir / "auto_backups"
                sys.stdout = None  # type: ignore[assignment]
                srv_mod._STD_LOG_STREAMS.clear()
                srv_mod.ensure_std_streams()
                bk_data = srv_mod.build_backup()
                prev_name = srv_mod.restore_backup(bk_data)
                self.assertTrue((app_dir / prev_name).is_dir())
                self.assertIsNotNone(srv_mod._STD_LOG_FILE)
                self.assertFalse(srv_mod._STD_LOG_FILE.closed)
            finally:
                srv_mod.release_std_log()
                sys.stdout, sys.stderr = orig_std[0], orig_std[1]
                srv_mod._STD_LOG_FILE = orig_std[2]
                srv_mod._STD_LOG_STREAMS[:] = orig_std[3]
                srv_mod.DATA_DIR, srv_mod.FILES_DIR = orig_data, orig_files
                (srv_mod.CONFIG_PATH, srv_mod.STATE_PATH, srv_mod.DRAFTS_PATH, srv_mod.ATTEMPTS_PATH, srv_mod.MISTAKES_PATH, srv_mod.PAPERS_DIR, srv_mod.SNAP_HISTORY_PATH, srv_mod.AUTO_BACKUPS_DIR) = orig_paths

            # 6. build_release sets 0o755 on start.sh
            test_zip = pathlib.Path(tmp) / "rel_test.zip"
            build_release.build_release(test_zip, "ZJU学习规划看板")
            with zipfile.ZipFile(test_zip, "r") as zf:
                sh_info = zf.getinfo("ZJU学习规划看板/start.sh")
                self.assertEqual((sh_info.external_attr >> 16) & 0o777, 0o755)

    def test_theme_pack_api_and_backup_protection(self) -> None:
        self.assertTrue((ROOT / "docs" / "THEME_GUIDE.md").is_file())
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = pathlib.Path(tmp) / "data"
            port = free_port()
            env = {**os.environ, "ZJU_DATA_DIR": str(data_dir)}
            proc = subprocess.Popen(
                [sys.executable, str(SERVER_PY), "--port", str(port), "--no-browser"],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                base = f"http://127.0.0.1:{port}"
                wait_for_health(base, proc)
                html_doc = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                token = extract_token(html_doc)
                headers = {"Content-Type": "application/json", "X-ZJU-Token": token}

                # 1. Empty initial listing + directories initialized
                self.assertTrue((data_dir / "themes" / "colors").is_dir())
                self.assertTrue((data_dir / "themes" / "layouts").is_dir())
                listing = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/themes", headers={"X-ZJU-Token": token}), timeout=3).read().decode("utf-8"))
                self.assertTrue(listing["ok"])
                self.assertEqual(listing["colors"], [])
                self.assertEqual(listing["layouts"], [])

                # 2. Import valid color and layout CSS files + metadata parsing
                color_css = (
                    "/* @name 夜幕茶金 */\n"
                    "/* @base dark */\n"
                    "/* @desc 暗夜护眼茶金 */\n"
                    "/* @author tester */\n"
                    "/* @swatches #181a1f #22252b #c9985a #6ea68b */\n"
                    ":root { color-scheme: dark; --accent: #c9985a; }\n"
                )
                layout_css = (
                    "/* @name 宽屏手账 */\n"
                    "/* @desc 增大留白 */\n"
                    "/* @author tester */\n"
                    ".main { padding: 40px 56px; }\n"
                )
                imp_c = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/themes/import",
                    data=json.dumps({"kind": "colors", "filename": "night_tea.css", "css": color_css}).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertTrue(imp_c["ok"])
                self.assertEqual(imp_c["theme"]["name"], "夜幕茶金")
                self.assertEqual(imp_c["theme"]["base"], "dark")
                self.assertEqual(imp_c["theme"]["author"], "tester")
                self.assertEqual(imp_c["theme"]["swatches"], ["#181a1f", "#22252b", "#c9985a", "#6ea68b"])

                imp_l = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/themes/import",
                    data=json.dumps({"kind": "layouts", "filename": "wide_journal.css", "css": layout_css}).encode("utf-8"),
                    headers=headers, method="POST",
                ), timeout=3).read().decode("utf-8"))
                self.assertTrue(imp_l["ok"])
                self.assertEqual(imp_l["theme"]["id"], "custom:layouts:wide_journal.css")

                listing2 = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/themes", headers={"X-ZJU-Token": token}), timeout=3).read().decode("utf-8"))
                self.assertEqual(len(listing2["colors"]), 1)
                self.assertEqual(len(listing2["layouts"]), 1)

                # 3. Security rejections (path traversal, extension, script/style/js/import, >128KB)
                bad_cases = [
                    ("colors", "../evil.css", ":root{--bg:#fff;}"),
                    ("colors", "bad.txt", ":root{--bg:#fff;}"),
                    ("colors", "evil1.css", "/* <script>alert(1)</script> */ :root{}"),
                    ("colors", "evil2.css", ":root{} </style><img onerror=alert(1)>"),
                    ("colors", "evil3.css", "body { background: url(javascript:alert(1)); }"),
                    ("colors", "evil4.css", '@import url("https://evil.example/x.css"); :root{}'),
                    ("colors", "huge.css", ":root { --x: '" + ("a" * (129 * 1024)) + "'; }"),
                ]
                for b_kind, b_name, b_css in bad_cases:
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(urllib.request.Request(
                            base + "/api/themes/import",
                            data=json.dumps({"kind": b_kind, "filename": b_name, "css": b_css}).encode("utf-8"),
                            headers=headers, method="POST",
                        ), timeout=3)
                    self.assertEqual(ctx.exception.code, 400, f"Expected 400 for {b_name}")
                    ctx.exception.close()

                # 4. Serve CSS + ?download=1 header
                with urllib.request.urlopen(urllib.request.Request(
                    base + "/api/themes/colors/night_tea.css", headers={"X-ZJU-Token": token}
                ), timeout=3) as resp:
                    self.assertIn("text/css", resp.headers.get("Content-Type", ""))
                    self.assertEqual(resp.read().decode("utf-8"), color_css)
                with urllib.request.urlopen(urllib.request.Request(
                    base + "/api/themes/colors/night_tea.css?download=1", headers={"X-ZJU-Token": token}
                ), timeout=3) as resp_dl:
                    self.assertIn("attachment", resp_dl.headers.get("Content-Disposition", ""))

                # 5. /api/cleanup preserves theme files
                json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/cleanup", data=b"{}", headers=headers, method="POST"
                ), timeout=3).read().decode("utf-8"))
                self.assertTrue((data_dir / "themes" / "colors" / "night_tea.css").is_file())
                self.assertTrue((data_dir / "themes" / "layouts" / "wide_journal.css").is_file())

                # 6. ZIP backup packs themes & restore restores them
                zip_bytes = urllib.request.urlopen(urllib.request.Request(
                    base + "/api/backup-archive", headers={"X-ZJU-Token": token}
                ), timeout=5).read()
                with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn("themes/colors/night_tea.css", names)
                    self.assertIn("themes/layouts/wide_journal.css", names)

                # Delete custom CSS, restore ZIP -> both come back
                urllib.request.urlopen(urllib.request.Request(
                    base + "/api/themes/colors/night_tea.css", headers={"X-ZJU-Token": token}, method="DELETE"
                ), timeout=3).close()
                self.assertFalse((data_dir / "themes" / "colors" / "night_tea.css").exists())
                urllib.request.urlopen(urllib.request.Request(
                    base + "/api/backup-archive", data=zip_bytes,
                    headers={"Content-Type": "application/zip", "X-ZJU-Token": token}, method="POST",
                ), timeout=5).close()
                self.assertTrue((data_dir / "themes" / "colors" / "night_tea.css").is_file())
                self.assertTrue((data_dir / "themes" / "layouts" / "wide_journal.css").is_file())

                # 7. JSON backup omits CSS text, and restoring JSON backup preserves existing themes
                bk_json_raw = urllib.request.urlopen(urllib.request.Request(
                    base + "/api/backup", headers={"X-ZJU-Token": token}
                ), timeout=3).read().decode("utf-8")
                self.assertNotIn("夜幕茶金", bk_json_raw)
                bk_payload = json.loads(bk_json_raw)["backup"]
                urllib.request.urlopen(urllib.request.Request(
                    base + "/api/backup", data=json.dumps(bk_payload).encode("utf-8"), headers=headers, method="POST"
                ), timeout=3).close()
                self.assertTrue((data_dir / "themes" / "colors" / "night_tea.css").is_file())
                self.assertTrue((data_dir / "themes" / "layouts" / "wide_journal.css").is_file())

                # 8. DELETE removes file and subsequent GET returns 404
                del_res = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/themes/colors/night_tea.css", headers={"X-ZJU-Token": token}, method="DELETE"
                ), timeout=3).read().decode("utf-8"))
                self.assertTrue(del_res["deleted"])
                with self.assertRaises(urllib.error.HTTPError) as ctx404:
                    urllib.request.urlopen(urllib.request.Request(
                        base + "/api/themes/colors/night_tea.css", headers={"X-ZJU-Token": token}
                    ), timeout=3)
                self.assertEqual(ctx404.exception.code, 404)
                ctx404.exception.close()

                urllib.request.urlopen(urllib.request.Request(
                    base + "/api/shutdown", data=b"{}", headers=headers, method="POST"
                ), timeout=3).close()
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_pdf_page_png_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = pathlib.Path(tmp) / "data"
            port = free_port()
            env = {**os.environ, "ZJU_DATA_DIR": str(data_dir)}
            proc = subprocess.Popen(
                [sys.executable, str(SERVER_PY), "--port", str(port), "--no-browser"],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                base = f"http://127.0.0.1:{port}"
                health = wait_for_health(base, proc)
                html_doc = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                token = extract_token(html_doc)
                headers = {"Content-Type": "application/json", "X-ZJU-Token": token}

                # 1. Invalid filenames rejected with 403; invalid page rejected with 400
                for bad_path in ("/files/pdf-page/../secret.pdf?page=1", "/files/pdf-page/0123456789abcdef.png?page=1"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(base + bad_path, timeout=3)
                    self.assertEqual(ctx.exception.code, 403)
                    ctx.exception.close()
                with self.assertRaises(urllib.error.HTTPError) as ctx_bad_page:
                    urllib.request.urlopen(base + "/files/pdf-page/0123456789abcdef.pdf?page=0", timeout=3)
                self.assertEqual(ctx_bad_page.exception.code, 400)
                ctx_bad_page.exception.close()

                # 2. If PyMuPDF is installed, verify real 2-page PDF -> PNG rendering, auto-crop & manual box-crop
                if health.get("pdfRaster"):
                    import struct
                    import pymupdf

                    def _png_size(png_data: bytes) -> tuple[int, int]:
                        self.assertTrue(png_data.startswith(b"\x89PNG\r\n\x1a\n"))
                        w, h = struct.unpack(">II", png_data[16:24])
                        return w, h

                    pdf_name = "0123456789abcdef0123456789abcdef.pdf"
                    pdf_path = data_dir / "files" / pdf_name
                    pdf_path.parent.mkdir(parents=True, exist_ok=True)
                    doc = pymupdf.open()
                    p1 = doc.new_page(width=595, height=842)
                    p1.insert_text((60, 80), "5. Evaluate the limit of sin(x)/x as x -> 0.")
                    p1.insert_text((60, 240), "6. Find y''(0) where x = y*exp(y), y > -1.")
                    p1.insert_text((60, 262), "   Show your steps clearly.")
                    # Leave large blank answer area from y=280 to y=600
                    p1.insert_text((60, 620), "7. Prove that the series converges uniformly.")
                    p2 = doc.new_page(width=595, height=842)
                    p2.insert_text((60, 72), "8. Page 2 Calculus Problem")
                    doc.save(pdf_path)
                    doc.close()

                    with urllib.request.urlopen(base + f"/files/pdf-page/{pdf_name}?page=1", timeout=5) as r1:
                        self.assertEqual(r1.status, 200)
                        self.assertEqual(r1.headers.get("Content-Type"), "image/png")
                        self.assertEqual(r1.headers.get("X-PDF-Page-Count"), "2")
                        b1 = r1.read()
                        _, full_h = _png_size(b1)
                    with urllib.request.urlopen(base + f"/files/pdf-page/{pdf_name}?page=2", timeout=5) as r2:
                        self.assertEqual(r2.status, 200)
                        _png_size(r2.read())
                    # Cached repeat hit
                    with urllib.request.urlopen(base + f"/files/pdf-page/{pdf_name}?page=1", timeout=5) as r1c:
                        self.assertEqual(r1c.read(), b1)
                    # Out of range page -> 404
                    with self.assertRaises(urllib.error.HTTPError) as ctx_oof:
                        urllib.request.urlopen(base + f"/files/pdf-page/{pdf_name}?page=3", timeout=3)
                    self.assertEqual(ctx_oof.exception.code, 404)
                    ctx_oof.exception.close()

                    # Auto single-question crop for Question 6 -> compact height (< 45% of full page)
                    crop_url = f"{base}/files/pdf-crop/{pdf_name}?page=1&num=6&q=y%27%27(0)"
                    with urllib.request.urlopen(crop_url, timeout=5) as rc:
                        self.assertEqual(rc.status, 200)
                        self.assertEqual(rc.headers.get("Content-Type"), "image/png")
                        crop_bytes = rc.read()
                        _, crop_h = _png_size(crop_bytes)
                        self.assertLess(crop_h, full_h * 0.45)

                    # Missing question number -> 404
                    with self.assertRaises(urllib.error.HTTPError) as ctx_qmiss:
                        urllib.request.urlopen(base + f"/files/pdf-crop/{pdf_name}?page=1&num=99", timeout=3)
                    self.assertEqual(ctx_qmiss.exception.code, 404)
                    ctx_qmiss.exception.close()

                    # Manual box crop POST /api/pdf-crop -> saved /files/<hash>.png
                    box_req = urllib.request.Request(
                        base + "/api/pdf-crop",
                        data=json.dumps({
                            "fileUrl": f"/files/{pdf_name}",
                            "page": 1,
                            "rect": [0.06, 0.25, 0.92, 0.40],
                        }).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    box_res = json.loads(urllib.request.urlopen(box_req, timeout=5).read().decode("utf-8"))
                    self.assertTrue(box_res.get("ok"))
                    self.assertRegex(box_res.get("url", ""), r"^/files/[0-9a-f]{64}\.png$")
                    with urllib.request.urlopen(base + box_res["url"], timeout=3) as rsaved:
                        _png_size(rsaved.read())

                    # Invalid manual rect rejected with 400
                    bad_box_req = urllib.request.Request(
                        base + "/api/pdf-crop",
                        data=json.dumps({
                            "fileUrl": f"/files/{pdf_name}",
                            "page": 1,
                            "rect": [0.5, 0.5, 0.505, 0.505],
                        }).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_box:
                        urllib.request.urlopen(bad_box_req, timeout=3)
                    self.assertEqual(ctx_box.exception.code, 400)
                    ctx_box.exception.close()

                urllib.request.urlopen(urllib.request.Request(
                    base + "/api/shutdown", data=b"{}", headers=headers, method="POST"
                ), timeout=3).close()
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_bugfix_regressions_from_mistakes_cleanup_draft_delete_and_backup(self) -> None:
        import importlib
        import zipfile
        sys.path.insert(0, str(ROOT))
        try:
            srv_mod = importlib.import_module("server")
        finally:
            if str(ROOT) in sys.path:
                sys.path.remove(str(ROOT))

        # 1. _collect_draft_images keeps both outer paper.fileUrl and inner gradedSnapshot paper.fileUrl
        collected = srv_mod._collect_draft_images({
            "paper": {"fileUrl": "/files/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.pdf", "questions": []},
            "gradedSnapshot": {
                "paper": {"fileUrl": "/files/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.pdf", "questions": []},
            },
        })
        self.assertIn("/files/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.pdf", collected)
        self.assertIn("/files/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.pdf", collected)

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = pathlib.Path(tmp) / "data"
            port = free_port()
            env = {**os.environ, "ZJU_DATA_DIR": str(data_dir)}
            proc = subprocess.Popen(
                [sys.executable, str(SERVER_PY), "--port", str(port), "--no-browser"],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                base = f"http://127.0.0.1:{port}"
                wait_for_health(base, proc)
                html_doc = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8")
                token = extract_token(html_doc)
                headers = {"Content-Type": "application/json", "X-ZJU-Token": token}

                def post_json(path: str, payload: dict) -> dict:
                    req = urllib.request.Request(
                        base + path,
                        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                # 2. /api/papers/from-mistakes succeeds for hand-entered & C mistakes (no UnboundLocalError)
                m_res = post_json("/api/mistakes", {
                    "items": [
                        {
                            "subject": "c",
                            "paperTitle": "C 语言指针手录错题",
                            "prompt": "写出交换两个整数的函数。",
                            "questionType": "code",
                        },
                        {
                            "subject": "calc",
                            "paperTitle": "微积分手录错题",
                            "prompt": r"求 $\lim_{x\to 0}\frac{\sin x}{x}$。",
                            "questionType": "math",
                        },
                    ],
                })
                m_ids = m_res["savedIds"]
                paper_res = post_json("/api/papers/from-mistakes", {"mistakeIds": m_ids})
                self.assertTrue(paper_res.get("ok"))
                qs = paper_res["paper"]["questions"]
                self.assertEqual(len(qs), 2)
                self.assertEqual(qs[0]["language"], "c")
                self.assertEqual(qs[1]["language"], "python")

                # 3. DELETE /api/drafts/<pid> rejects stale baseVersion with 409, accepts matching version
                pid = paper_res["paper"]["id"]
                dr1 = post_json("/api/drafts", {
                    "paperId": pid,
                    "baseVersion": 0,
                    "draft": {"answers": {"q1": {"text": "v1"}}, "remainingSec": 600, "updatedAt": 1001},
                })
                ver1 = int(dr1["draft"]["updatedAt"])
                dr2 = post_json("/api/drafts", {
                    "paperId": pid,
                    "baseVersion": ver1,
                    "draft": {"answers": {"q1": {"text": "v2"}}, "remainingSec": 590, "updatedAt": 1002},
                })
                ver2 = int(dr2["draft"]["updatedAt"])
                with self.assertRaises(urllib.error.HTTPError) as ctx_409:
                    urllib.request.urlopen(urllib.request.Request(
                        f"{base}/api/drafts/{pid}?baseVersion={ver1}",
                        headers={"X-ZJU-Token": token},
                        method="DELETE",
                    ), timeout=3)
                self.assertEqual(ctx_409.exception.code, 409)
                ctx_409.exception.close()
                # Draft v2 must still exist
                drafts_after = json.loads(urllib.request.urlopen(urllib.request.Request(
                    base + "/api/drafts", headers={"X-ZJU-Token": token}, method="GET"
                ), timeout=3).read().decode("utf-8"))
                self.assertIn(pid, drafts_after.get("drafts", {}))
                # Matching baseVersion deletes cleanly
                urllib.request.urlopen(urllib.request.Request(
                    f"{base}/api/drafts/{pid}?baseVersion={ver2}",
                    headers={"X-ZJU-Token": token},
                    method="DELETE",
                ), timeout=3).close()

                # 4. GET /api/backup-archive reports missing referenced attachments via header & manifest
                valid_m = post_json("/api/mistakes", {
                    "items": [{
                        "subject": "calc",
                        "paperTitle": "实图删盘测试",
                        "prompt": "保留引用后再删磁盘文件",
                        "refImages": ["data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="],
                    }],
                })
                ref_url = valid_m["mistakes"][0]["refImages"][0]
                ref_file = data_dir / "files" / ref_url.split("/files/")[1]
                self.assertTrue(ref_file.exists())
                ref_file.unlink()

                with urllib.request.urlopen(urllib.request.Request(
                    base + "/api/backup-archive", headers={"X-ZJU-Token": token}, method="GET"
                ), timeout=5) as bresp:
                    self.assertEqual(bresp.headers.get("X-Backup-Missing-Count"), "1")
                    zip_bytes = bresp.read()
                with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                    self.assertEqual(manifest.get("missingFiles"), [ref_file.name])

                # 5. /api/cleanup aborts with 400 and preserves old files when mistakes.json is corrupted
                old_file = data_dir / "files" / "dddddddddddddddddddddddddddddddd.png"
                old_file.parent.mkdir(parents=True, exist_ok=True)
                old_file.write_bytes(b"keep-me-safe")
                stale_ts = time.time() - 180
                os.utime(old_file, (stale_ts, stale_ts))
                (data_dir / "mistakes.json").write_text("{corrupt-json", encoding="utf-8")

                with self.assertRaises(urllib.error.HTTPError) as ctx_clean:
                    urllib.request.urlopen(urllib.request.Request(
                        base + "/api/cleanup", data=b"{}", headers=headers, method="POST"
                    ), timeout=5)
                self.assertEqual(ctx_clean.exception.code, 400)
                ctx_clean.exception.close()
                self.assertTrue(old_file.exists())

                urllib.request.urlopen(urllib.request.Request(
                    base + "/api/shutdown", data=b"{}", headers=headers, method="POST"
                ), timeout=3).close()
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
