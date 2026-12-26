"""Unit and HTTP tests for Official Douyin CLI + TikHub dual-channel integration."""

import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import director_pipeline as director
import douyin_connectors as douyin
import server
import settings_store as settings


SAMPLE_VAL = "your_tikhub_api_key"


class _FakeHTTPResponse:
    def __init__(self, payload, status=200):
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.status = status

    def read(self, size=-1):
        return self._body if size < 0 else self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class DouyinConnectorsUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.settings_path = self.root / "settings.json"
        self.director_dir = self.root / "director"

    def tearDown(self):
        self.tmp.cleanup()

    def test_extract_douyin_url_and_base_url_normalization(self):
        share = "4.82 复制打开抖音，看看【测试】的作品 https://v.douyin.com/iRNBho6u/，直接复制即可"
        self.assertEqual(douyin.extract_douyin_url(share), "https://v.douyin.com/iRNBho6u/")
        self.assertIsNone(douyin.extract_douyin_url("https://example.com/video/123"))
        self.assertIsNone(douyin.extract_douyin_url(""))
        self.assertEqual(douyin.normalize_tikhub_base_url("https://mcp.tikhub.io/"), "https://api.tikhub.io")
        self.assertEqual(douyin.normalize_tikhub_base_url(""), "https://api.tikhub.io")

    def test_official_cli_status_qr_login_and_videos_mocked(self):
        fake_cli = self.root / "douyin-open-cli"
        fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_qr = self.root / "qr.png"
        fake_qr.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        settings.update_settings({"douyin_cli_path": str(fake_cli)}, self.settings_path)

        def runner(args, **_kwargs):
            if args[1:] == ["--version"]:
                return subprocess.CompletedProcess(args, 0, stdout="douyin-open-cli version 1.0.12\n", stderr="")
            if args[1:3] == ["auth", "status"]:
                return subprocess.CompletedProcess(
                    args, 0,
                    stdout=json.dumps({"ok": True, "data": {"logged_in": True, "open_id": "oid_123"}}),
                    stderr="",
                )
            if "--begin" in args:
                return subprocess.CompletedProcess(
                    args, 0,
                    stdout=json.dumps({"ok": True, "data": {
                        "status": "pending", "qr_image_path": str(fake_qr), "expires_at": "2026-12-07T17:00:00+08:00"
                    }}),
                    stderr="",
                )
            if "--complete" in args:
                return subprocess.CompletedProcess(
                    args, 0,
                    stdout=json.dumps({"ok": True, "data": {"status": "success", "open_id": "oid_123"}}),
                    stderr="",
                )
            if args[1:3] == ["video", "list"]:
                return subprocess.CompletedProcess(
                    args, 0,
                    stdout=json.dumps({"ok": True, "data": {"list": [{
                        "item_id": "7400001", "title": "按点下班为什么像做贼",
                        "statistics": {"play_count": 12000, "digg_count": 880, "comment_count": 95, "share_count": 40},
                    }]}}),
                    stderr="",
                )
            raise AssertionError(f"Unexpected args: {args}")

        status = douyin.get_douyin_cli_status(settings_path=self.settings_path, runner=runner)
        self.assertTrue(status["installed"])
        self.assertTrue(status["logged_in"])
        self.assertIn("1.0.12", status["version"])

        qr = douyin.begin_douyin_qr_login(settings_path=self.settings_path, runner=runner)
        self.assertEqual(qr["status"], "pending")
        self.assertEqual(qr["qr_image_path"], str(fake_qr))

        done = douyin.complete_douyin_qr_login(settings_path=self.settings_path, runner=runner)
        self.assertEqual(done["status"], "authorized")

        vids = douyin.list_official_videos(
            data_dir=self.director_dir, settings_path=self.settings_path, runner=runner, refresh=True)
        self.assertEqual(len(vids["videos"]), 1)
        self.assertEqual(vids["videos"][0]["title"], "按点下班为什么像做贼")
        self.assertEqual(vids["videos"][0]["play_count"], 12000)

    def test_tikhub_hot_search_video_retry_and_trends_integration(self):
        settings.update_settings({"tikhub_api_key": SAMPLE_VAL}, self.settings_path)
        calls = {"count": 0}

        def opener(req, timeout=10):
            calls["count"] += 1
            self.assertEqual(req.get_header("Authorization"), f"Bearer {SAMPLE_VAL}")
            if "fetch_hot_search_result" in req.full_url:
                if calls["count"] == 1:
                    raise HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b""))
                return _FakeHTTPResponse({"code": 200, "data": {"data": {"word_list": [
                    {"word": "应届生按点下班有多难", "hot_value": 9800000, "label_name": "热"}
                ]}}})
            if "fetch_one_video_by_share_url" in req.full_url:
                return _FakeHTTPResponse({"code": 200, "data": {"aweme_detail": {
                    "aweme_id": "7500001",
                    "desc": "老板周五五点五十发需求，我直接关电脑走了！你敢吗？",
                    "duration": 38500,
                    "author": {"nickname": "职场阿凯"},
                    "statistics": {"digg_count": 5200, "comment_count": 310, "share_count": 120, "collect_count": 400},
                    "text_extra": [{"hashtag_name": "应届生职场"}],
                    "video": {"play_addr": {"url_list": ["https://example.invalid/video.mp4"]}},
                }}})
            return _FakeHTTPResponse({"code": 200, "data": {"ok": True}})

        rows = douyin.fetch_tikhub_douyin_hot_search(settings_path=self.settings_path, opener=opener)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "应届生按点下班有多难")
        self.assertGreaterEqual(calls["count"], 2)

        analyzed = douyin.analyze_douyin_share_url(
            "看看这条 https://v.douyin.com/abc123/",
            data_dir=self.director_dir, settings_path=self.settings_path, opener=opener, save=True,
        )
        self.assertEqual(analyzed["douyin_meta"]["author"], "职场阿凯")
        self.assertEqual(analyzed["douyin_meta"]["stats"]["digg_count"], 5200)
        self.assertEqual(analyzed["douyin_meta"]["duration_sec"], 38.5)
        self.assertTrue(analyzed["skeleton_formula"]["template_text"])

    def test_tikhub_auth_error_and_settings_masking(self):
        settings.update_settings({"tikhub_api_key": SAMPLE_VAL}, self.settings_path)
        pub = settings.public_settings(self.settings_path)
        self.assertTrue(pub["has_tikhub_key"])
        self.assertNotIn("tikhub_api_key", pub)
        self.assertNotIn(SAMPLE_VAL, json.dumps(pub))
        self.assertTrue(pub["tikhub_key_masked"].startswith("***"))

        def unauthorized(req, timeout=10):
            raise HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

        with self.assertRaises(ValueError):
            douyin.tikhub_request("/api/v1/test", settings_path=self.settings_path, opener=unauthorized)

        cleared = settings.update_settings({"clear_tikhub_key": True}, self.settings_path)
        self.assertEqual(cleared["tikhub_api_key"], "")


class DouyinHTTPTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = server.ProjectStore(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def request(self, path, method="GET", body=None):
        client, peer = socket.socketpair()
        raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1", "Connection: close"]
        if body is not None:
            headers += ["Content-Type: application/json", f"Content-Length: {len(raw)}"]
        client.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + raw)
        srv = type("Srv", (), {"store": self.store})()
        server.Handler(peer, ("127.0.0.1", 0), srv)
        peer.close()
        chunks = []
        while True:
            part = client.recv(65536)
            if not part:
                break
            chunks.append(part)
        client.close()
        head, _, payload = b"".join(chunks).partition(b"\r\n\r\n")
        status = int(head.splitlines()[0].split()[1])
        return status, payload

    def test_douyin_http_routes(self):
        qr_file = Path(self.tmp.name) / "login_qr.png"
        qr_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

        with patch.object(douyin, "get_douyin_cli_status", return_value={
            "installed": True, "path": "/stub/douyin-open-cli", "version": "1.0.12",
            "logged_in": False, "credential_status": "unauthenticated", "account": {}, "message": "已安装"
        }):
            status, body = self.request("/api/douyin/official/status")
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["installed"])

        with patch.object(douyin, "begin_douyin_qr_login", return_value={
            "status": "pending", "qr_image_path": str(qr_file),
            "expires_at": "2026-12-07T17:00:00+08:00", "verification_url": "", "message": "请扫码"
        }):
            status, body = self.request("/api/douyin/official/login/begin", "POST", {})
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertTrue(data["has_qr_image"])
            self.assertNotIn("qr_image_path", data)

        status, png = self.request("/api/douyin/official/qr")
        self.assertEqual(status, 200)
        self.assertTrue(png.startswith(b"\x89PNG"))

        with patch.object(douyin, "complete_douyin_qr_login", return_value={
            "status": "authorized", "retry_after_seconds": 0, "account": {"open_id": "oid"}, "message": "成功"
        }):
            status, body = self.request("/api/douyin/official/login/complete", "POST", {})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["status"], "authorized")

        # After completion, old QR is cleared
        status, _ = self.request("/api/douyin/official/qr")
        self.assertEqual(status, 404)

        with patch.object(douyin, "probe_tikhub", return_value=True):
            status, body = self.request("/api/settings", "PATCH", {"tikhub_api_key": SAMPLE_VAL})
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["has_tikhub_key"])
            status, body = self.request("/api/settings/test-connection", "POST",
                                        {"target": "tikhub", "check_live": True})
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["ok"])


if __name__ == "__main__":
    unittest.main()
