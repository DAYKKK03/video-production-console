"""Phase 3 HTTP tests. Dispatch and browser rendering are injected, while all media exports are real."""

import base64
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET

import review_publish
from server import ROOT, ProjectStore, SAMPLES
from visual_pipeline import prepare_render_bundle
from test_phase2 import MockRenderer, QuietHandler, ffmpeg


class PhaseThreeTest(unittest.TestCase):
    def setUp(self):
        self.index = (ROOT / "data" / "projects.json").read_bytes()
        self.state = Path(self.enter_temp())
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler, bind_and_activate=False)
        self.addCleanup(self.service.server_close)
        self.dispatched = threading.Event()
        self.release_dispatch = threading.Event()
        self.renderer = MockRenderer()
        self.draft_root = self.state / "剪映测试草稿箱"
        self.store = self.service.store = ProjectStore(self.state, render_runner=self.render,
                                                       revision_dispatcher=self.dispatch, draft_root=self.draft_root)
        self.addCleanup(self.finish_jobs)
        guard = patch.object(review_publish, "dispatch_revision", side_effect=AssertionError("real dispatcher forbidden"))
        guard.start()
        self.addCleanup(guard.stop)

    def enter_temp(self):
        temporary = tempfile.TemporaryDirectory(prefix=".phase3-test-", dir=ROOT)
        self.addCleanup(temporary.cleanup)
        return temporary.name

    def tearDown(self):
        self.assertEqual((ROOT / "data" / "projects.json").read_bytes(), self.index)

    def finish_jobs(self):
        self.release_dispatch.set()
        self.renderer.release.set()
        deadline = time.monotonic() + 15
        while any(job["state"] in review_publish.REVISION_ACTIVE for job in self.store.revision_jobs.values()):
            self.assertLess(time.monotonic(), deadline, "mock revision did not finish")
            time.sleep(0.02)

    def request(self, route, method="GET", body=None, headers=None):
        client, server = socket.socketpair()
        with client, server:
            thread = threading.Thread(target=self.service.finish_request, args=(server, ("127.0.0.1", 0)))
            thread.start()
            connection = HTTPConnection("127.0.0.1")
            connection.sock = client
            client.settimeout(180)
            try:
                headers = dict(headers or {})
                if body is not None:
                    body = json.dumps(body, ensure_ascii=False).encode()
                    headers["Content-Type"] = "application/json"
                connection.request(method, route, body=body, headers=headers)
                response = connection.getresponse()
                data = response.read()
                if response.headers.get_content_type() == "application/json":
                    data = json.loads(data)
                return response.status, response.headers, data
            finally:
                connection.close()
                thread.join(20)

    def api(self, route, method="GET", body=None, status=200):
        actual, _, value = self.request(route, method, body)
        self.assertEqual(actual, status, value)
        return value

    def create_project(self, title="审片自检", lines=None):
        project = self.api("/api/projects", "POST", {"title": title, "lines": lines or ["这是一句台词"]}, 201)
        return project, self.store.directory(project["id"]), f"/api/projects/{project['id']}"

    def note(self, thumbnail=""):
        return {"id": "a-1", "time_sec": 1.2, "frame": 36, "timecode": "00:01.06",
                "boxes": [{"x": 0.12, "y": 0.3, "w": 0.4, "h": 0.2}],
                "region_text": "左中", "tags": ["画面动效", "花字字幕"], "is_global": False,
                "text": "把红框中的花字抬高\n保持当前节奏", "status": "待修改",
                "thumbnail": thumbnail, "version_label": "v1"}

    def seed_project(self, project, directory, seconds=2):
        audio = directory / "audio"
        (audio / "timeline.js").write_text(f"window.TL = {{ duration: {seconds} }};", encoding="utf-8")
        ffmpeg("-f", "lavfi", "-i", "sine=frequency=440", "-t", seconds, audio / "audio_preview.wav")
        for name in ("vo_stem", "bgm_stem", "sfx_stem"):
            os.link(audio / "audio_preview.wav", audio / f"{name}.wav")
        cues = [{"start": 0, "end": 1.5, "text": project["lines"][0]["text"]}]
        entry = {"version": "v1", "filename": "v1.mp4", "style": project["style"], "aspect": project["aspect"],
                 "duration": seconds, "build_id": None}
        project = self.store.save({**project, "status": "audio_locked", "duration": seconds,
                                   "cues": cues, "versions": [entry]})
        ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=64x96:r=30", "-i", audio / "audio_preview.wav",
               "-t", seconds, "-c:v", "libx264", "-c:a", "aac", directory / "output" / "v1.mp4")
        return prepare_render_bundle(directory, project["style"], project["aspect"])[0]

    def dispatch(self, directory, order_path):
        markdown = order_path.read_text(encoding="utf-8")
        index = directory / "render" / "复古剪纸_9x16" / "index.html"
        assert str(index) in markdown and "禁止启动 Google Chrome" in markdown
        assert "把红框中的花字抬高" in markdown and "note_001.jpg" in markdown
        with index.open("a", encoding="utf-8") as stream:
            stream.write("\n<!-- injected revision -->\n")
        self.dispatched.set()
        if not self.release_dispatch.wait(12):
            raise RuntimeError("test did not release the dispatcher")

    def render(self, command, on_line):
        assert "<!-- injected revision -->" in Path(command[2]).read_text(encoding="utf-8")
        self.renderer(command, on_line)

    def wait_status(self, route, expected, job_id):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            data = self.api(route + "/revision-status")
            self.assertEqual(data["job_id"], job_id)
            if data["state"] in (expected, "error"):
                self.assertEqual(data["state"], expected, data)
                return data
            time.sleep(0.04)
        self.fail(f"revision did not reach {expected}: {data}")

    def test_reviews_order_and_auto_revision(self):
        project, directory, route = self.create_project()
        index = self.seed_project(project, directory)
        before = (directory / "output" / "v1.mp4").read_bytes()
        image = self.state / "reference.jpg"
        ffmpeg("-f", "lavfi", "-i", "color=c=red:s=64x96", "-frames:v", 1, "-update", 1, image)
        thumbnail = "data:image/jpeg;base64," + base64.b64encode(image.read_bytes()).decode()
        self.assertEqual(self.api(route + "/reviews"), {"notes": []})
        self.assertEqual(self.api(route + "/revision-status")["state"], "idle")
        notes = [self.note(thumbnail), {**self.note(), "id": "a-2", "text": "确认项不进入工单", "status": "已确认"}]
        self.assertEqual(self.api(route + "/reviews", "PUT", {"notes": notes}), {"notes": notes})
        self.assertEqual(json.loads((directory / "reviews.json").read_text(encoding="utf-8")), notes)
        self.assertEqual(self.api(route + "/reviews")["notes"], notes)
        self.api(route + "/reviews", "PUT", {"notes": [{**notes[0], "thumbnail": "data:image/png;base64,!"}]}, 400)
        self.assertEqual(self.api(route + "/reviews")["notes"], notes)

        manual = self.api(route + "/revision", "POST", {"auto_run": False})
        self.assertTrue(manual["path"].endswith("rev_001.md"))
        self.assertEqual(manual["pending_count"], 1)
        self.assertIn("00:01.06", manual["markdown"])
        self.assertIn("note_001.jpg", manual["markdown"])
        self.assertNotIn("确认项不进入工单", manual["markdown"])
        self.assertEqual(self.api(manual["url"]).decode(), manual["markdown"])
        self.assertEqual(self.api(manual["frames"][0]["url"]), image.read_bytes())
        self.assertFalse(self.dispatched.is_set())

        self.renderer.release.clear()
        auto = self.api(route + "/revision", "POST", {"auto_run": True}, 202)
        self.assertTrue(auto["path"].endswith("rev_002.md"))
        self.assertTrue(self.dispatched.wait(5))
        dispatching = self.wait_status(route, "dispatching_codex", auto["job_id"])
        self.assertEqual(dispatching["latest_version"], "v1")
        self.api(route + "/render-video", "POST", {"scope": "full"}, 409)
        self.release_dispatch.set()
        self.assertTrue(self.renderer.frame.wait(5))
        self.wait_status(route, "rerendering", auto["job_id"])
        self.renderer.release.set()
        done = self.wait_status(route, "done", auto["job_id"])
        self.assertEqual((done["latest_version"], done["result_version"], done["progress_pct"]), ("v2", "v2", 100))
        self.assertEqual([item["version"] for item in done["versions"]], ["v1", "v2"])
        self.assertEqual((directory / "output" / "v1.mp4").read_bytes(), before)
        self.assertIn("injected revision", index.read_text(encoding="utf-8"))
        result = review_publish.suibian.probe(directory / "output" / "v2.mp4")
        self.assertIsNotNone(review_publish.suibian.media_stream(result, "audio"))
        self.assertEqual(self.api(route + "/reviews")["notes"], notes)

    def test_failed_revision_restores_entry_and_preserves_versions(self):
        project, directory, route = self.create_project()
        index = self.seed_project(project, directory)
        original = index.read_bytes()

        def failed_dispatch(directory, order):
            index.write_text("partial update", encoding="utf-8")
            raise RuntimeError("注入的派发故障")

        self.store.revision_dispatcher = failed_dispatch
        self.api(route + "/reviews", "PUT", {"notes": [self.note()]})
        result = self.api(route + "/revision", "POST", {"auto_run": True}, 202)
        failed = self.wait_status(route, "error", result["job_id"])
        self.assertIn("注入的派发故障", failed["error"])
        self.assertEqual(failed["latest_version"], "v1")
        self.assertEqual(index.read_bytes(), original)
        self.assertFalse((directory / "output" / "v2.mp4").exists())

    def test_sample_review_persistence_without_dispatch(self):
        route = "/api/projects/episode-06"
        self.assertEqual(self.api(route + "/revision-status")["latest_version"], "v1")
        self.api(route + "/reviews", "PUT", {"notes": [self.note()]})
        path = self.state / "data" / "sample_reviews" / "episode-06.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [self.note()])
        self.assertEqual(self.api(route + "/reviews")["notes"], [self.note()])
        order = self.api(route + "/revision", "POST", {"auto_run": True})
        self.assertFalse(order["auto_run"])
        self.assertFalse(self.dispatched.is_set())
        self.assertTrue(Path(order["path"]).is_file())
        self.api(route, "PUT", {"title": "保持样例源"}, 409)

    def assert_export(self, receipt):
        paths = {key: Path(value) for key, value in receipt["files"].items()}
        self.assertTrue(all(path.exists() for path in paths.values()))
        content = self.api(receipt["urls"]["draft_content"])
        self.assertEqual([item["type"] for item in content["tracks"]], ["video", "text", "audio", "audio", "audio"])
        for material in content["materials"]["audios"] + content["materials"]["videos"]:
            self.assertTrue(Path(material["path"]).is_file(), material)
        self.assertTrue(all(track["segments"] for track in content["tracks"]))
        xml = ET.fromstring(self.api(receipt["urls"]["fcpxml"]))
        self.assertEqual(xml.tag, "fcpxml")
        for ref in xml.findall(".//media-rep"):
            self.assertTrue(Path(unquote(urlsplit(ref.attrib["src"]).path)).is_file())
        self.assertIn("分轨摆放说明.tsv", list(path.name for path in paths["manual_pack"].iterdir()))
        return paths

    def pixels(self, path, seconds, crop):
        command = ["ffmpeg", "-nostdin", "-v", "error", "-ss", str(seconds), "-i", str(path),
                   "-vf", crop + ",scale=48:24,format=gray", "-frames:v", "1", "-f", "rawvideo", "-"]
        data = subprocess.check_output(command, timeout=15)
        self.assertEqual(len(data), 48 * 24)
        return data

    def test_sample_daily_and_suibian_publish(self):
        route = "/api/projects/episode-06/publish"
        source = SAMPLES["episode-06"][1]
        daily = self.api(route, "POST", {"mode": "daily", "install_to_jianying": True})
        daily_paths = self.assert_export(daily)
        self.assertEqual(daily_paths["video"].name, "日常发布成片.mp4")
        self.assertEqual(daily_paths["video"].read_bytes(), source.read_bytes())
        self.assertIn("#按点下班", daily["copy_text"])
        self.assertEqual(daily["jianying"]["state"], "manual")
        self.assertTrue(any("cp -Rn" in cmd for cmd in daily["jianying"]["commands"]))
        self.assertIn("建议标题", self.api(daily["urls"]["checklist"]).decode())
        status, headers, data = self.request(daily["urls"]["video"], headers={"Range": "bytes=0-31"})
        self.assertEqual((status, len(data), headers["Content-Type"]), (206, 32, "video/mp4"))

        result = self.api(route, "POST", {"mode": "suibian"})
        paths = self.assert_export(result)
        self.assertEqual(paths["video"].name, "随变参赛成片.mp4")
        self.assertTrue(result["passed"], result["checks"])
        self.assertTrue(result["padded"])
        self.assertIn(review_publish.suibian.TITLE_TAG, result["copy_text"])
        self.assertGreaterEqual(result["duration"], 30.5)
        self.assertLess(result["duration"], 30.58)
        guard = review_publish.suibian
        metadata = guard.probe(paths["video"])
        self.assertEqual(guard.video_size(guard.media_stream(metadata, "video")), (1080, 1920))
        self.assertIsNotNone(guard.media_stream(metadata, "audio"))
        badge_size = guard.video_size(guard.media_stream(guard.probe(review_publish.BADGE_ASSET), "video"))
        x, y = guard.badge_position(1080, 1920, *badge_size)
        crop = f"crop={badge_size[0]}:{badge_size[1]}:{x}:{y}"
        distance = lambda a, b: sum(abs(x - y) for x, y in zip(a, b)) / len(a)
        self.assertGreater(distance(self.pixels(source, 1, crop), self.pixels(paths["video"], 1, crop)), 6)
        self.assertLess(distance(self.pixels(source, 4, crop), self.pixels(paths["video"], 4, crop)), 3)
        self.assertLess(distance(self.pixels(paths["video"], 30.1, crop), self.pixels(paths["video"], 30.3, crop)), 2)
        self.assertIn("前 3 秒", self.api(result["urls"]["checklist"]).decode())
        self.assertEqual(self.api(daily["urls"]["checklist"]).decode(), daily_paths["checklist"].read_text(encoding="utf-8"))
        self.api("/media/projects/episode-06/publish/" + quote("../project.json"), status=404)
        symlink = paths["video"].parent / "outside.txt"
        symlink.symlink_to(self.state / "data" / "projects.json")
        self.api("/media/projects/episode-06/publish/outside.txt", status=404)

    def test_custom_publish_reports_violations_and_registers_draft(self):
        project, directory, route = self.create_project("自建出片", ["与即梦对照"])
        self.seed_project(project, directory)
        self.draft_root.mkdir()
        registry = self.draft_root / "root_meta_info.json"
        prior = b'{"all_draft_store": [], "draft_ids": 0}'
        registry.write_bytes(prior)
        run = subprocess.run

        def isolated_run(argv, *args, **kwargs):
            if argv == ["pgrep", "-ix", "JianyingPro"]:
                return subprocess.CompletedProcess(argv, 1)
            return run(argv, *args, **kwargs)

        with patch.object(subprocess, "run", isolated_run):
            result = self.api(route + "/publish", "POST", {"mode": "suibian", "pad_short": False,
                                                            "install_to_jianying": True})
        self.assert_export(result)
        self.assertFalse(result["passed"])
        self.assertFalse(result["padded"])
        self.assertAlmostEqual(result["duration"], 2, delta=0.1)
        self.assertTrue(all(not entry["passed"] for entry in result["checks"].values()))
        self.assertIn("即梦", result["checks"]["competitor_words"]["detail"])
        self.assertEqual(result["jianying"]["state"], "installed")
        installed = Path(result["jianying"]["path"])
        self.assertTrue((installed / "draft_content.json").is_file())
        self.assertEqual((self.draft_root / "root_meta_info.json.bak_before_dashi").read_bytes(), prior)
        entry = json.loads(registry.read_text(encoding="utf-8"))["all_draft_store"][0]
        self.assertEqual(Path(entry["draft_fold_path"]), installed)
        draft = json.loads((installed / "draft_content.json").read_text(encoding="utf-8"))
        self.assertTrue(all(installed in Path(mat["path"]).parents for mat in draft["materials"]["audios"]))


if __name__ == "__main__":
    unittest.main()
