"""Workshop HTTP contracts with isolated state, real media and an injected slide renderer."""

from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch
import wave

import server
from test_auto_cut_pipeline import make_wav, pcm, PHRASES, RATE
from test_phase4_skins_and_director_ui import QuietHandler
from test_repurpose_pipeline import png


class WorkshopHTTPTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler, bind_and_activate=False)
        self.addCleanup(self.service.server_close)
        with patch.object(server.ProjectStore, "initial_samples", return_value={}):
            self.store = self.service.store = server.ProjectStore(self.root)
        project = self.api("/api/projects", {"title": "下班前的会议", "lines": ["先听原话。", "结论放在最前面。"]}, 201)
        self.route = "/api/projects/" + project["id"]
        self.media = "/media/projects/" + project["id"]
        self.directory = self.store.directory(project["id"])
        self.source = self.root / "原始 口播.wav"

    def request(self, method, path, data=None, headers=None):
        client, peer = socket.socketpair()
        with client, peer:
            client.settimeout(20)
            worker = Thread(target=self.service.finish_request, args=(peer, ("127.0.0.1", 0)))
            worker.start()
            conn = HTTPConnection("127.0.0.1", timeout=20)
            conn.sock = client
            try:
                conn.request(method, path, data, headers or {})
                response = conn.getresponse()
                raw = response.read()
                return response.status, response.headers, raw
            finally:
                conn.close()
                worker.join(20)

    def api(self, path, body=None, status=200):
        method = "GET" if body is None else "POST"
        data = None if body is None else json.dumps(body).encode()
        code, _, raw = self.request(method, path, data, {"Content-Type": "application/json"})
        self.assertEqual(code, status, raw)
        return json.loads(raw)

    def upload(self, query=""):
        make_wav(self.source, PHRASES)
        code, _, raw = self.request("POST", self.route + "/upload-voice" + query, self.source.read_bytes(),
                                    {"Content-Type": "application/octet-stream", "X-Filename": "speech.wav"})
        self.assertEqual(code, 201, raw)
        return json.loads(raw)

    def check_trim(self, project, report):
        self.assertEqual(report, project["auto_cut_report"])
        self.assertEqual(json.loads(Path(report["report_path"]).read_text()), report)
        self.assertAlmostEqual(report["original_duration"], 6.0, places=2)
        self.assertGreater(report["saved_seconds"], 2)
        status, _, audio = self.request("GET", project["uploaded_voice"]["url"])
        self.assertEqual(status, 200)
        self.assertEqual(audio, Path(report["output_path"]).read_bytes())
        self.assertEqual(self.api(self.route)["uploaded_voice"], project["uploaded_voice"])

    def test_manual_cut_preserves_source_and_repeat_uses_same_take(self):
        self.upload()
        result = self.api(self.route + "/auto-cut", {})
        self.check_trim(result["project"], result["report"])
        self.assertEqual(self.source.read_bytes(), (self.directory / "audio/uploaded_voice.wav").read_bytes())
        repeated = self.api(self.route + "/auto-cut", {})
        self.assertEqual(result["report"], repeated["report"])

    def test_cut_on_binary_upload_and_replace_with_plain_upload(self):
        project = self.upload("?auto_cut=1")
        self.check_trim(project, project["auto_cut_report"])
        self.assertFalse(self.upload().get("auto_cut_report"))

    def test_cut_on_multipart_upload(self):
        make_wav(self.source, PHRASES)
        data = (b'--boundary\r\nContent-Disposition: form-data; name="auto_cut"\r\n\r\n1\r\n'
                b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="take.wav"\r\n'
                b'Content-Type: audio/wav\r\n\r\n' + self.source.read_bytes() + b'\r\n--boundary--\r\n')
        code, _, raw = self.request("POST", self.route + "/upload-voice", data,
                                    {"Content-Type": "multipart/form-data; boundary=boundary"})
        self.assertEqual(code, 201, raw)
        project = json.loads(raw)
        self.check_trim(project, project["auto_cut_report"])

    def test_cut_uses_preview_fallback_and_rejects_external_link(self):
        self.api(self.route + "/auto-cut", {}, 409)
        make_wav(self.source, PHRASES)
        preview = self.directory / "audio/audio_preview.wav"
        preview.symlink_to(self.source)
        self.api(self.route + "/auto-cut", {}, 409)
        preview.unlink()
        take = self.directory / "audio/builds/earlier"
        take.mkdir(parents=True)
        (take / preview.name).write_bytes(self.source.read_bytes())
        preview.symlink_to(take / preview.name)
        result = self.api(self.route + "/auto-cut", {})
        self.check_trim(result["project"], result["report"])
        self.assertEqual(preview.read_bytes(), self.source.read_bytes())

    def test_failed_auto_upload_preserves_previous_recording(self):
        original = self.upload()
        make_wav(self.source, [(1, 0)])
        code, _, _ = self.request("POST", self.route + "/upload-voice?auto_cut=1",
                                  self.source.read_bytes(), {"X-Filename": "empty.wav"})
        self.assertEqual(code, 400)
        self.assertEqual(original, self.api(self.route))
        self.assertNotEqual((self.directory / "audio/uploaded_voice.wav").read_bytes(), self.source.read_bytes())

    def test_pack_slides_persist_and_each_png_is_downloadable(self):
        self.api(self.route + "/repurpose/slides", {}, 409)
        result = self.api(self.route + "/repurpose", {"engine": "fast"})
        pack = result["pack"]
        self.assertEqual(pack, self.api(self.route)["repurpose_pack"])
        self.assertEqual(pack, json.loads((self.directory / "repurpose/repurpose_pack.json").read_text()))
        self.assertIn("style=", pack["wechat_article"]["inline_html"])
        self.assertTrue(pack["social_thread"]["thread_posts"])
        fixture = png(1080, 1440)

        def render(argv, on_line):
            prefix = argv[argv.index("--prefix") + 1]
            target = Path(argv[argv.index("--outdir") + 1]) / (prefix + "_静帧_0.00s.png")
            target.write_bytes(fixture)

        self.store.render_runner = Mock(side_effect=render)
        cards = self.api(self.route + "/repurpose/slides", {"style": "手绘笔记"})["slides"]
        self.assertEqual(len(cards), len(pack["xiaohongshu"]["slides"]))
        self.assertIn(len(cards), (4, 5, 6))
        self.assertEqual(self.store.render_runner.call_count, len(cards))
        for index, card in enumerate(cards, 1):
            self.assertEqual(card["url"], self.media + f"/repurpose/slides/slide_{index:02}.png")
            code, headers, data = self.request("GET", card["url"])
            self.assertEqual((code, headers.get_content_type(), data), (200, "image/png", fixture))
        self.assertEqual(cards, self.api(self.route)["repurpose_slides"])
        self.assertFalse(self.api(self.route + "/repurpose", {})["project"]["repurpose_slides"])

    def test_subtitle_styles_and_attachment_downloads(self):
        for preset in ("viral_gold", "apple_clean", "cinema_sub"):
            result = self.api(self.route + "/subtitles", {"style_preset": preset})
            self.assertEqual(result["subtitle_count"], 2)
            for key, filename, marker in (("srt_url", "subtitles.srt", " --> "),
                                          ("ass_url", "subtitles_styled.ass", "Style: " + preset)):
                with self.subTest(preset=preset, filename=filename):
                    self.assertEqual(result[key], self.media + "/subtitles/" + filename)
                    status, headers, body = self.request("GET", result[key])
                    self.assertEqual(status, 200)
                    self.assertEqual(headers.get_content_disposition(), "attachment")
                    self.assertEqual(headers.get_filename(), filename)
                    self.assertIn(marker, body.decode())
                    self.assertEqual(body, (self.directory / "subtitles" / filename).read_bytes())
        self.api(self.route + "/subtitles", {"style_preset": "unknown"}, 400)
        self.assertEqual(self.api(self.route)["subtitles"]["style_preset"], "cinema_sub")

    def test_export_state_survives_restart_and_script_edits_clear_stale_results(self):
        pack = self.api(self.route + "/repurpose", {})["pack"]
        self.api(self.route + "/subtitles", {"style_preset": "apple_clean"})
        self.service.store = server.ProjectStore(self.root)
        restored = self.api(self.route)
        self.assertEqual(restored["repurpose_pack"], pack)
        self.assertEqual(restored["subtitles"]["style_preset"], "apple_clean")
        status, _, _ = self.request("PUT", self.route, json.dumps({"lines": ["更新后的台词"]}).encode(),
                                    {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        edited = self.api(self.route)
        self.assertNotIn("repurpose_pack", edited)
        self.assertNotIn("subtitles", edited)

    def test_media_whitelists_reject_traversal_and_symlinks(self):
        secret = self.root / "private.txt"
        secret.write_text("private")
        for folder, file in (("repurpose/slides", "slide_01.png"), ("subtitles", "subtitles.srt")):
            target = self.directory / folder
            target.mkdir(parents=True)
            (target / file).symlink_to(secret)
            for name in (file, "draft.txt", "..%2fproject.json", "%2e%2e%2f%2e%2e%2fprivate.txt",
                         "%252e%252e%252fprivate.txt", "slide_1.png", "slide_01.png.bak"):
                with self.subTest(folder=folder, name=name):
                    code, _, _ = self.request("GET", self.media + "/" + folder + "/" + name)
                    self.assertEqual(code, 404)
        self.api(self.route + "/subtitles", {}, 400)

    def test_suggest_and_extract_from_local_media(self):
        # One 36-second sound interval avoids an expensive synthetic speech generator.
        make_wav(self.source, [(1, 170)])
        frames, rate = pcm(self.source)
        with wave.open(str(self.source), "wb") as wav:
            wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            wav.writeframes(frames * 36)
        result = self.api("/api/director/clips/suggest", {"media_path": str(self.source),
                          "target_min_sec": 30, "target_max_sec": 50})
        self.assertEqual(len(result["clips"]), 1)
        clip = result["clips"][0]
        self.assertGreaterEqual(clip["speech_density"], 0.99)
        self.assertEqual(clip["duration_sec"], 36)
        selection = {"media_path": str(self.source), "start_sec": 1, "end_sec": 3, "label": "../../口播"}
        paths = []
        for _ in range(2):
            saved = self.api("/api/director/clips/extract", selection)
            path = Path(saved["output_path"])
            self.assertEqual(path.parent, self.root / "data/director/clips")
            self.assertEqual(saved["duration_sec"], 2)
            self.assertEqual(pcm(path), (frames * 2, RATE))
            paths.append(path)
        self.assertNotEqual(*paths)

    def test_clip_input_validation(self):
        make_wav(self.source, [(1, 170)])
        for name in ("../原始 口播.wav", "https://example.invalid/movie.mp4", str(self.directory / "project.json")):
            self.api("/api/director/clips/suggest", {"media_path": name}, 400)
        self.api("/api/director/clips/suggest", {"media_path": str(self.source),
                 "target_min_sec": 50, "target_max_sec": 30}, 400)
        for start, end in ((False, 1), (1, 0), (0, 100)):
            self.api("/api/director/clips/extract", {"media_path": str(self.source),
                     "start_sec": start, "end_sec": end, "label": "口播"}, 400)


if __name__ == "__main__":
    unittest.main()
