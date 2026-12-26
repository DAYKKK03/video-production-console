"""Offline HTTP coverage for cover generation and the script vault."""

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote, urlsplit

import cover_pipeline
import server
import test_cover_pipeline as cover_fixtures
import test_phase4_skins_and_director_ui as http_fixtures


VAULT = "/api/director/vault"


class CoverVaultHTTPTest(unittest.TestCase):
    # The existing socket-pair client exercises the real handler without a TCP listener.
    request = http_fixtures.PhaseFourTest.request

    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="cover-vault-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.vault = self.root / "剧本储备库"
        vault_path = patch.object(server, "VAULT_DIR", self.vault)
        vault_path.start()
        self.addCleanup(vault_path.stop)
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), http_fixtures.QuietHandler,
                                           bind_and_activate=False)
        self.addCleanup(self.service.server_close)
        self.png = cover_fixtures.CoverTests.png()
        self.renderer = Mock(side_effect=self.write_still)
        with patch.object(server.ProjectStore, "initial_samples", return_value={}):
            self.store = self.service.store = server.ProjectStore(self.root / "state",
                                                                  render_runner=self.renderer)

    def write_still(self, command, on_line):
        options = dict(zip(command[3::2], command[4::2]))
        self.assertEqual((options["--format"], options["--stills"]), ("png", "0"))
        target = Path(options["--outdir"]) / (options["--prefix"] + "_静帧_0.00s.png")
        target.write_bytes(self.png)

    def api(self, path, method="GET", body=None, status=200):
        actual, mime, result = self.request(path, method, body)
        self.assertEqual((actual, mime), (status, "application/json"), result)
        return result

    def test_cover_layouts(self):
        self.assertEqual(self.api("/api/cover/layouts"), {"layouts": cover_pipeline.list_cover_layouts()})

    def test_generate_cover_persist_preview_and_regenerate(self):
        project = self.api("/api/projects", "POST", {"title": "原项目", "style": "手绘笔记"}, 201)
        route = "/api/projects/" + project["id"]
        form = {"title": "先下班", "subtitle": "一段对话", "badge": "小D随变剧 · EP01",
                "style": "立体卡通", "layout": "editorial_card"}
        result = self.api(route + "/cover", "POST", form)
        self.renderer.assert_called_once()
        cover = result["cover"]
        self.assertEqual({key: cover[key] for key in form}, form)
        self.assertEqual((cover["width"], cover["height"], cover["format"]), (1080, 1920, "png"))
        preview = urlsplit(result["preview_url"])
        self.assertEqual(preview.path, "/media/projects/" + project["id"] + "/cover/cover_9x16.png")
        self.assertRegex(preview.query, r"^v=.+")
        self.assertEqual(self.request(result["preview_url"]), (200, "image/png", self.png))
        self.assertEqual(self.api(route)["cover"], cover)
        saved = self.store.directory(project["id"]) / "project.json"
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["cover"], cover)

        updated = self.api(route + "/cover", "POST", {"layout": "minimal_apple"})
        self.assertEqual((updated["cover"]["title"], updated["cover"]["style"]), ("原项目", "手绘笔记"))
        self.assertNotEqual(result["preview_url"], updated["preview_url"])
        self.renderer.side_effect = RuntimeError("模拟渲染失败")
        self.api(route + "/cover", "POST", form, status=422)
        self.assertEqual(self.api(route)["cover"], updated["cover"])
        self.assertEqual(self.request(updated["preview_url"]), (200, "image/png", self.png))

    def test_cover_media_is_limited_to_project_png(self):
        project = self.api("/api/projects", "POST", {"title": "媒体路径"}, 201)
        directory = self.store.directory(project["id"]) / "cover"
        directory.mkdir(exist_ok=True)
        media = "/media/projects/" + project["id"] + "/cover/"
        (directory / "cover_stage.html").write_text("stage")
        self.api(media + "cover_stage.html", status=404)
        outside = self.root / "outside.png"
        outside.write_bytes(self.png)
        (directory / "cover_9x16.png").symlink_to(outside)
        self.api(media + "cover_9x16.png", status=404)

    def write_script(self):
        self.vault.mkdir()
        filename = "小D随变剧-EP01-先下班.json"
        script = {"title": "先下班", "mode": "suibian", "style": "立体卡通", "topic": "临下班加急",
                  "lines": [{"speaker": "阿凯", "text": "六点了，还要改？", "emphasis": ["六点", "改"], "sfx": "叮"},
                            {"speaker": "小D", "text": "我明早接着改。", "emphasis": [], "sfx": "无"}],
                  "health": {"score": 100, "est_duration_sec": 3.5}}
        (self.vault / filename).write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
        return filename, script

    def test_vault_list_load_and_import_complete_script(self):
        filename, script = self.write_script()
        [summary] = self.api(VAULT)["scripts"]
        expected = {"filename": filename, "line_count": 2, "est_duration_sec": 3.5, "score": 100,
                    "hook": script["lines"][0]["text"],
                    **{key: script[key] for key in ("title", "mode", "style", "topic")}}
        self.assertEqual({key: summary[key] for key in expected}, expected)
        entry = VAULT + "/" + quote(summary["id"], safe="")
        detail = self.api(entry)["script"]
        self.assertEqual({key: detail[key] for key in script}, script)
        created = self.api(entry + "/import", "POST", {}, 201)
        project = self.api("/api/projects/" + created["project_id"])
        self.assertEqual(created["project"], project)
        self.assertEqual(project["director_source"]["lines"], script["lines"])
        for key in ("title", "mode", "style"):
            self.assertEqual(project[key], script[key])
        self.assertEqual(
            [(row["text"], row["speaker"], row["keywords"], row["sfx_hint"]) for row in project["lines"]],
            [(row["text"], row["speaker"], "、".join(row["emphasis"]), row["sfx"]) for row in script["lines"]],
        )
        self.assertEqual(self.api(VAULT)["scripts"], [summary])
        self.assertEqual(self.api(entry)["script"], detail)

    def test_missing_vault_and_invalid_import_leave_catalog_empty(self):
        self.assertEqual(self.api(VAULT)["scripts"], [])
        self.write_script()
        for item in ("0" * 32, "..%2Foutside", "%2E%2E"):
            with self.subTest(item=item):
                self.assertIn(self.request(VAULT + "/" + item + "/import", "POST", {})[0], (400, 404))
        self.assertEqual(self.api("/api/projects"), [])


if __name__ == "__main__":
    unittest.main()
