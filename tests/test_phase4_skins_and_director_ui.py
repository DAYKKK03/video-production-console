"""Exercise the skin catalog and director workbench without Chrome or public network."""

from collections import Counter
from html.parser import HTMLParser
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import socket
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import quote

import director_pipeline
from server import Handler, ProjectStore, ROOT


SKINS = ("胡泊电影科普", "复古剪纸", "超现实拼贴", "手绘笔记", "黑底科技", "立体卡通", "扁平流程图", "复古报刊", "霓虹赛博")
DIRECTOR = "/api/director"


class QuietHandler(Handler):
    def log_message(self, *args):
        pass


class WorkbenchHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = Counter()
        self.style_select = None
        self.styles = {}
        self.option = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids[attrs["id"]] += 1
        if tag == "select" and attrs.get("name") == "style":
            self.style_select = attrs["id"]
            self.styles[self.style_select] = []
        if tag == "option" and self.style_select:
            self.option = [attrs.get("value"), "", "selected" in attrs]

    def handle_data(self, data):
        if self.option is not None:
            self.option[1] += data

    def handle_endtag(self, tag):
        if tag == "option" and self.option is not None:
            value, label, selected = self.option
            self.styles[self.style_select].append((value or label.strip(), selected))
            self.option = None
        if tag == "select":
            self.style_select = None


class PhaseFourTest(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory(prefix="phase4-test-")
        self.addCleanup(state.cleanup)
        self.state = Path(state.name)
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler, bind_and_activate=False)
        self.addCleanup(self.service.server_close)
        self.store = self.service.store = ProjectStore(self.state)

    def request(self, path, method="GET", payload=None):
        # A socket pair runs the real HTTP handler without binding a port.
        client, worker = socket.socketpair()
        with client, worker:
            thread = Thread(target=self.service.finish_request, args=(worker, ("127.0.0.1", 0)))
            thread.start()
            connection = HTTPConnection("127.0.0.1", timeout=10)
            connection.sock = client
            client.settimeout(10)
            try:
                data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
                headers = {"Content-Type": "application/json"} if data is not None else {}
                connection.request(method, path, body=data, headers=headers)
                response = connection.getresponse()
                body = response.read()
                mime = response.headers.get_content_type()
                return response.status, mime, json.loads(body) if mime == "application/json" else body
            finally:
                connection.close()
                thread.join(10)

    def json_ok(self, path, method="GET", payload=None):
        status, mime, result = self.request(path, method, payload)
        self.assertEqual((status, mime), (200, "application/json"), result)
        return result

    def test_all_skins_have_metadata_and_safe_jpeg_previews(self):
        result = self.json_ok("/api/styles")
        self.assertEqual(tuple(style["name"] for style in result["styles"]), SKINS)
        for style in result["styles"]:
            name = style["name"]
            with self.subTest(name=name):
                template = ("skins/复古剪纸_9x16_模板.html" if name == "复古剪纸" else
                            f"../可复用资产库/dashi-9x16竖屏母版库/{name}/模板_9x16.html")
                self.assertEqual(style["template_path"], template)
                self.assertTrue(style["exists"] and (ROOT / template).is_file())
                self.assertTrue(style["tagline"] and style["best_for"])
                self.assertIn("9x16", style["aspects"])
                url = f"/api/styles/{quote(name)}/preview"
                self.assertEqual(style["preview_url"], url)
                status, mime, photo = self.request(url)
                self.assertEqual((status, mime), (200, "image/jpeg"))
                self.assertTrue(photo.startswith(b"\xff\xd8") and photo.endswith(b"\xff\xd9"))
                self.assertEqual(photo, (ROOT / "skins" / "previews" / f"{name}.jpg").read_bytes())
        for name in ("unknown", "%2e%2e", "%2e%2e%2fserver.py", "%5c", "%00", "%FF"):
            self.assertEqual(self.request(f"/api/styles/{name}/preview")[0], 404)

    def test_switch_to_new_skin_and_serve_rendered_stills(self):
        photo = (ROOT / "skins" / "previews" / "霓虹赛博.jpg").read_bytes()

        def runner(command, _on_line):
            index = Path(command[2])
            self.assertEqual(index.parent.name, "霓虹赛博_9x16")
            self.assertEqual(
                index.read_bytes(),
                (ROOT.parent / "可复用资产库/dashi-9x16竖屏母版库/霓虹赛博/模板_9x16.html").read_bytes(),
            )
            self.assertTrue((index.parent / "动效部件.js").is_file())
            self.assertIn("window.DURATION = TL.duration", (index.parent / "timeline.js").read_text())
            out = Path(command[command.index("--outdir") + 1])
            for second in command[command.index("--stills") + 1].split(","):
                (out / f"still_静帧_{second}s.jpg").write_bytes(photo)

        self.store.render_runner = runner
        status, _, project = self.request("/api/projects", "POST", {
            "title": "画风换皮验收", "lines": ["工位上弹出消息。"],
        })
        self.assertEqual(status, 201)
        route = f"/api/projects/{project['id']}"
        audio = self.store.directory(project["id"]) / "audio"
        (audio / "audio_preview.wav").touch()
        (audio / "timeline.js").write_text("window.TL = {duration: 10};", encoding="utf-8")
        self.store.save({**project, "status": "audio_ready", "duration": 10})
        result = self.json_ok(route + "/render-stills", "POST", {"style": "霓虹赛博", "aspect": "9x16"})
        self.assertEqual(len(result["stills"]), 3)
        self.assertEqual(self.json_ok(route)["style"], "霓虹赛博")
        for frame in result["stills"]:
            self.assertEqual(self.request(frame["url"]), (200, "image/jpeg", photo))
        self.assertEqual(self.request(route + "/render-stills", "POST", {"aspect": "16x9"})[0], 400)

    def test_trends_refresh_and_cache_with_mocked_sources(self):
        self.assertEqual(self.json_ok(DIRECTOR + "/trends")["items"], [])
        self.assertEqual(self.request(DIRECTOR + "/trends/refresh", "POST", {"keywords": "加班"})[0], 400)

        def source(request, *, timeout):
            if request.host == "www.v2ex.com":
                return BytesIO(json.dumps([{"title": "周五加班又被临时叫回"}]).encode())
            raise OSError("offline test fixture")

        with patch.object(director_pipeline, "urlopen", side_effect=source) as opener:
            refreshed = self.json_ok(DIRECTOR + "/trends/refresh", "POST", {"keywords": ["加班", "职场"]})
            self.assertEqual(opener.call_count, 5)
            self.assertEqual(self.json_ok(DIRECTOR + "/trends/refresh", "POST")["keywords"], ["加班", "职场"])
        self.assertEqual(refreshed["keywords"], ["加班", "职场"])
        item, = refreshed["items"]
        self.assertEqual((item["source_name"], item["matched_keywords"]), ("V2EX", ["加班"]))
        self.assertTrue(item["score"] > 0 and item["suggested_angle"] and item["recommended_skin"] in SKINS)
        self.assertEqual(self.json_ok(DIRECTOR + "/trends")["items"], refreshed["items"])
        self.assertTrue((self.store.director_dir / "trends_cache.json").is_file())

    def test_inspirations_create_read_filter_update_delete(self):
        route = DIRECTOR + "/inspirations"
        self.assertEqual(self.json_ok(route), [])
        first = self.json_ok(route, "POST", {"text": "又被甩锅了。"})
        self.assertEqual(first["tag"], "委屈")
        second = self.json_ok(route, "POST", {"text": "整理会议纪要的步骤", "tag": "干货", "title": "会议纪要"})
        filtered = self.json_ok(f"{route}?tag={quote('干货')}")
        self.assertEqual(filtered, [second])
        item_url = f"{route}/{first['id']}"
        updated = self.json_ok(item_url, "PATCH", {"text": "下班前又要改 PPT。", "tag": "荒诞"})
        self.assertEqual((updated["id"], updated["tag"], updated["text"]), (first["id"], "荒诞", "下班前又要改 PPT。"))
        self.assertEqual(self.request(item_url, "PATCH", {"tag": "unknown"})[0], 400)
        self.assertEqual(self.json_ok(item_url, "DELETE"), {"id": first["id"], "ok": True})
        self.assertEqual(self.request(item_url, "PATCH", {"text": "已删除"})[0], 404)
        self.assertEqual(self.request(item_url, "DELETE")[0], 404)
        self.assertEqual(self.json_ok(route), [second])

    def test_breakdown_accepts_text_and_local_srt_and_respects_save(self):
        route = DIRECTOR + "/breakdowns"
        fixture = self.state / "字幕.srt"
        fixture.write_text("1\n00:00:00,000 --> 00:00:02,500\n老板当众骂我！\n", encoding="utf-8")
        source = "https://example.test/post"
        item = self.json_ok(route + "/analyze", "POST", {
            "title": "测试字幕", "source_url": source, "media_path": str(fixture), "save": True,
        })
        self.assertEqual(item["source_url"], source)
        self.assertEqual(item["hook_analysis"]["type"], "社死现场")
        self.assertIn("当众", item["hook_analysis"]["conflict_words"])
        self.assertEqual(item["rhythm_table"][0]["end_sec"], 2.5)
        self.assertIn("【具体场景】", item["skeleton_formula"]["template_text"])
        unsaved = self.json_ok(route + "/analyze", "POST", {"text": "临下班，老板又发来加急活！", "save": False})
        self.assertNotEqual(item["id"], unsaved["id"])
        self.assertEqual(self.json_ok(route), [item])
        saved_url = f"{route}/{item['id']}"
        self.assertTrue(self.json_ok(saved_url, "DELETE")["ok"])
        self.assertEqual(self.json_ok(route), [])
        self.assertEqual(self.request(route + "/analyze", "POST", {"text": ["无效"]})[0], 400)

    def test_health_check_rewrites_and_flags_suibian_rules(self):
        route = DIRECTOR + "/health-check"
        script = "下班前老板发来消息。总而言之，剪映能赋能大家。"
        daily = self.json_ok(route, "POST", {"text": script, "mode": "daily"})
        checked = self.json_ok(route, "POST", {"text": script, "mode": "suibian"})
        self.assertTrue(checked["hook_check"]["passed"])
        self.assertLess(checked["score"], 100)
        self.assertEqual(checked["est_duration_sec"], round(checked["spoken_chars"] / 4.5, 1))
        self.assertTrue(checked["suibian_blocked"])
        self.assertFalse(daily["suibian_blocked"])
        self.assertEqual({warning["code"] for warning in checked["suibian_warnings"]},
                         {"restricted_term", "duration_too_short"})
        self.assertNotIn("赋能", checked["auto_cleaned_text"])
        self.assertEqual(self.request(route, "POST", {"text": script, "mode": "other"})[0], 400)

    def test_frontend_exposes_director_and_both_skin_selectors(self):
        status, mime, raw = self.request("/")
        self.assertEqual((status, mime), (200, "text/html"))
        html = raw.decode()
        self.assertRegex(html, r'<button\b[^>]*\bid="nav-director"[^>]*>编导台</button>')
        self.assertRegex(html, r'<button\b[^>]*\bid="nav-production"[^>]*>制片台</button>')
        page = WorkbenchHTML()
        page.feed(html)
        self.assertTrue(all(count == 1 for count in page.ids.values()))
        for control in ("trend-form", "inspiration-text", "breakdown-form", "health-form", "health-replace"):
            self.assertEqual(page.ids[control], 1)
        self.assertEqual(set(page.styles), {"create-style", "render-style", "cover-style"})
        for control in ("create-style", "render-style"):
            self.assertEqual(page.styles[control], [(name, index == 0) for index, name in enumerate(SKINS)])
        js_status, js_mime, js = self.request("/app.js")
        self.assertEqual((js_status, js_mime), (200, "text/javascript"))
        self.assertEqual(js, (ROOT / "web" / "app.js").read_bytes())
        result = subprocess.run(["node", "--check", str(ROOT / "web" / "app.js")],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
