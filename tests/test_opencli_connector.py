"""Unit and HTTP tests for the read-only OpenCLI connector."""

from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

import opencli_connector
import server


class QuietHandler(server.Handler):
    def log_message(self, *args):
        pass


def _proc(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(args=["opencli"], returncode=returncode, stdout=stdout, stderr=stderr)


class OpenCLIConnectorTests(unittest.TestCase):
    def test_status_parses_doctor_json(self):
        def fake_run(argv, *, timeout=20):
            if "--version" in argv:
                return _proc("2.0.3\n")
            return _proc(json.dumps({
                "ok": True,
                "data": {
                    "cliVersion": "2.0.3",
                    "daemonRunning": True,
                    "extensionConnected": False,
                    "latestExtensionVersion": "1.0.27",
                    "issues": ["Browser Bridge extension not connected"],
                },
            }))

        with patch.object(opencli_connector, "find_binary", return_value="/usr/local/bin/opencli"):
            info = opencli_connector.opencli_status(runner=fake_run)
        self.assertTrue(info["installed"])
        self.assertEqual(info["version"], "2.0.3")
        self.assertTrue(info["daemon_running"])
        self.assertFalse(info["extension_connected"])
        self.assertEqual(len(info["platforms"]), 5)

    def test_search_normalizes_items_and_enforces_whitelist(self):
        with self.assertRaises(ValueError):
            opencli_connector.opencli_search("unknown_site", "AI")

        def fake_run(argv, *, timeout=25):
            self.assertEqual(argv[1:3], ["xiaohongshu", "search"])
            self.assertEqual(argv[3], "AI 科普")
            return _proc(json.dumps({
                "ok": True,
                "data": [
                    {
                        "note_id": "n1",
                        "title": "为什么 AI 越用越笨？",
                        "author": {"nickname": "胡泊"},
                        "url": "https://example.com/n1",
                        "interact_info": {"liked_count": 1200, "comment_count": 88},
                    }
                ],
            }))

        with patch.object(opencli_connector, "find_binary", return_value="/usr/local/bin/opencli"):
            res = opencli_connector.opencli_search("xiaohongshu", "AI 科普", runner=fake_run)
        self.assertEqual(res["platform_name"], "小红书")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["items"][0]["author"], "胡泊")
        self.assertIn("赞 1200", res["items"][0]["metrics"])

    def test_search_returns_friendly_extension_error(self):
        def fake_run(argv, *, timeout=25):
            return _proc(json.dumps({"ok": False, "error": "Browser Bridge extension not connected"}), returncode=1)

        with patch.object(opencli_connector, "find_binary", return_value="/usr/local/bin/opencli"):
            with self.assertRaises(RuntimeError) as ctx:
                opencli_connector.opencli_search("douyin", "胡泊", runner=fake_run)
        self.assertIn("浏览器插件尚未连接", str(ctx.exception))

    def test_check_update_reports_new_version(self):
        def fake_run(argv, *, timeout=20):
            if "--version" in argv:
                return _proc("2.0.3\n")
            if "view" in argv:
                return _proc("2.1.0\n")
            return _proc("")

        with patch.object(opencli_connector, "find_binary", side_effect=lambda name="opencli": f"/bin/{name}"):
            res = opencli_connector.opencli_check_update(execute_upgrade=False, runner=fake_run)
        self.assertTrue(res["update_available"])
        self.assertEqual(res["latest_version"], "2.1.0")
        self.assertFalse(res["updated"])

    def test_http_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = server.ProjectStore(root / "projects", root / "director", root / "settings.json")
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
            httpd.store = store
            port = httpd.server_address[1]
            thread = Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                conn = HTTPConnection("127.0.0.1", port, timeout=10)
                with patch.object(opencli_connector, "opencli_status", return_value={"installed": True, "version": "2.0.3"}):
                    conn.request("GET", "/api/opencli/status")
                    r = conn.getresponse()
                    self.assertEqual(r.status, 200)
                    self.assertEqual(json.loads(r.read())["version"], "2.0.3")

                with patch.object(opencli_connector, "opencli_search", return_value={"platform": "bilibili", "count": 1, "items": [{"title": "测试"}]}):
                    body = json.dumps({"platform": "bilibili", "query": "AI"}).encode()
                    conn.request("POST", "/api/opencli/search", body=body, headers={"Content-Type": "application/json"})
                    r2 = conn.getresponse()
                    self.assertEqual(r2.status, 200)
                    self.assertEqual(json.loads(r2.read())["count"], 1)

                proj = store.create({"title": "测试分发项目", "lines": [{"text": "第一句台词"}]})
                pid = proj["id"]
                pdir = store.directory(pid)
                (pdir / "output").mkdir(parents=True, exist_ok=True)
                (pdir / "output" / "v1.mp4").write_bytes(b"fake-mp4")
                (pdir / "cover").mkdir(parents=True, exist_ok=True)
                (pdir / "cover" / "cover_3x4.jpg").write_bytes(b"fake-jpg")

                with patch.object(opencli_connector, "opencli_publish_douyin", return_value={
                    "platform": "douyin", "mode": "schedule", "message": "ok-dy"
                }) as mock_dy:
                    body = json.dumps({"project_id": pid, "title": "测试标题", "mode": "schedule"}).encode()
                    conn.request("POST", "/api/opencli/publish/douyin", body=body, headers={"Content-Type": "application/json"})
                    r3 = conn.getresponse()
                    self.assertEqual(r3.status, 200)
                    self.assertEqual(json.loads(r3.read())["message"], "ok-dy")
                    self.assertTrue(str(mock_dy.call_args.args[0]).endswith("v1.mp4"))
                    self.assertTrue(mock_dy.call_args.kwargs["cover_path"].endswith("cover_3x4.jpg"))

                with patch.object(opencli_connector, "opencli_publish_xiaohongshu", return_value={
                    "platform": "xiaohongshu", "draft": False, "message": "ok-xhs"
                }) as mock_xhs:
                    body = json.dumps({"project_id": pid, "title": "小红书测试", "content": "正文内容", "topics": "AI, 效率"}).encode()
                    conn.request("POST", "/api/opencli/publish/xiaohongshu", body=body, headers={"Content-Type": "application/json"})
                    r4 = conn.getresponse()
                    self.assertEqual(r4.status, 200)
                    self.assertEqual(json.loads(r4.read())["message"], "ok-xhs")
                    self.assertEqual(mock_xhs.call_args.kwargs["topics"], ["AI", "效率"])
                    self.assertEqual(len(mock_xhs.call_args.kwargs["image_paths"]), 1)
                conn.close()
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_publish_douyin_schedule_and_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "v4.mp4"
            cov = Path(tmp) / "cover_3x4.jpg"
            vid.write_bytes(b"mp4")
            cov.write_bytes(b"jpg")

            captured = []

            def fake_run(argv, *, timeout=180):
                captured.append(argv)
                return _proc(json.dumps({"ok": True, "data": {"status": "submitted"}}))

            with patch.object(opencli_connector, "find_binary", return_value="/usr/local/bin/opencli"):
                res_sched = opencli_connector.opencli_publish_douyin(
                    vid, title="OpenAI 先写错例", caption="正文 #AI", cover_path=cov, mode="schedule", runner=fake_run
                )
                res_draft = opencli_connector.opencli_publish_douyin(
                    vid, title="草稿测试", mode="draft", runner=fake_run
                )

            self.assertEqual(res_sched["mode"], "schedule")
            self.assertTrue(res_sched["schedule_at"])
            self.assertEqual(captured[0][1:3], ["douyin", "publish"])
            self.assertIn("--schedule", captured[0])
            self.assertIn("--cover", captured[0])

            self.assertEqual(res_draft["mode"], "draft")
            self.assertEqual(captured[1][1:3], ["douyin", "draft"])
            self.assertNotIn("--schedule", captured[1])

    def test_publish_xiaohongshu_direct(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "cover_3x4.jpg"
            img.write_bytes(b"jpg")
            captured = []

            def fake_run(argv, *, timeout=180):
                captured.append(argv)
                return _proc(json.dumps({"ok": True, "data": {"note_id": "abc"}}))

            with patch.object(opencli_connector, "find_binary", return_value="/usr/local/bin/opencli"):
                res = opencli_connector.opencli_publish_xiaohongshu(
                    "正文内容", title="小红书标题", image_paths=[img], topics=["#AI", "效率"], draft=False, runner=fake_run
                )

            self.assertFalse(res["draft"])
            self.assertEqual(res["image_count"], 1)
            self.assertEqual(captured[0][1:3], ["xiaohongshu", "publish"])
            self.assertIn("--topics", captured[0])
            self.assertIn("AI,效率", captured[0])
            self.assertIn("false", captured[0])

    def test_publish_xiaohongshu_retries_without_strict_topics(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "cover_3x4.jpg"
            img.write_bytes(b"jpg")
            calls = []

            def fake_run(argv, *, timeout=180):
                calls.append(argv)
                if len(calls) == 1:
                    return _proc(json.dumps({
                        "ok": False,
                        "error": 'Could not attach topic "AI幻觉": no real topic entity appeared after selection',
                    }), returncode=1)
                return _proc(json.dumps({"ok": True, "data": {"status": "published"}}))

            with patch.object(opencli_connector, "find_binary", return_value="/usr/local/bin/opencli"):
                res = opencli_connector.opencli_publish_xiaohongshu(
                    "正文内容", title="测试标题", image_paths=[img], topics=["AI幻觉", "OpenAI"], draft=False, runner=fake_run
                )

            self.assertEqual(len(calls), 2)
            self.assertIn("--topics", calls[0])
            self.assertNotIn("--topics", calls[1])
            self.assertIn("#AI幻觉", calls[1][3])
            self.assertIn("已直接发布到小红书", res["message"])

    def test_publish_douyin_retries_on_detached_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "v4.mp4"
            vid.write_bytes(b"mp4")
            calls = []

            def fake_run(argv, *, timeout=180):
                calls.append(argv)
                if len(calls) == 1:
                    return _proc(json.dumps({"ok": False, "error": "Detached while handling command."}), returncode=1)
                return _proc(json.dumps({"ok": True, "data": {"status": "scheduled"}}))

            with patch.object(opencli_connector, "find_binary", return_value="/usr/local/bin/opencli"):
                res = opencli_connector.opencli_publish_douyin(
                    vid, title="测试抖音", mode="schedule", runner=fake_run
                )

            self.assertEqual(len(calls), 2)
            self.assertIn("--site-session", calls[1])
            self.assertIn("ephemeral", calls[1])
            self.assertEqual(res["platform"], "douyin")


if __name__ == "__main__":
    unittest.main()
