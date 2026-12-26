"""Offline HTTP and pipeline coverage for the first UX backend batch."""

from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError
import wave

import audio_pipeline as audio
import director_pipeline as director
import review_publish
import server
import settings_store as settings


MINIMAX = "sk-minimax-fixture-1234"
LLM = "sk-llm-fixture-5678"
SCRIPT = ("刚毕业去公司那天我明明按时交完工作却在下班前被通知全组都要假装加班才能回家。"
          "我写了两行字，手机突然弹出消息，然后老板让我回去改稿；结果同事还在敲键盘。")


def write_wav(path, seconds=1, level=600):
    frames = int(48000 * seconds)
    pulse = (level.to_bytes(2, "little", signed=True) + (-level).to_bytes(2, "little", signed=True)) * 120
    pcm = (pulse * (frames // 240 + 1))[:2 * frames]
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        output.writeframes(pcm)
    return path


def stub_segments(rows, directory):
    return [write_wav(directory / f"stub_{index}.wav", 2 if "重配" in line["text"] else 0.7,
                      400 + index * 100) for index, line in enumerate(rows)]


def chat_response(document):
    content = document if isinstance(document, str) else json.dumps(document, ensure_ascii=False)
    return BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())


class QuietHandler(server.Handler):
    def log_message(self, fmt, *args):
        pass


class BackendTest(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="ux-batch1-")
        self.addCleanup(fixture.cleanup)
        self.fixture = Path(fixture.name).resolve()
        self.state = self.fixture / "state"
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler, bind_and_activate=False)
        self.addCleanup(self.service.server_close)
        with patch.object(server, "probe_duration", return_value=30):
            self.store = server.ProjectStore(self.state)
        self.service.store = self.store
        self.path = self.store.settings_path

    def request(self, route, method="GET", body=None, status=200):
        client, worker = socket.socketpair()
        with client, worker:
            client.settimeout(10)
            thread = threading.Thread(target=self.service.finish_request, args=(worker, ("127.0.0.1", 0)))
            thread.start()
            conn = HTTPConnection("127.0.0.1", timeout=10)
            conn.sock = client
            try:
                value = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
                conn.request(method, route, body=value, headers={"Content-Type": "application/json"} if value else {})
                response = conn.getresponse()
                raw = response.read()
                result = json.loads(raw) if response.headers.get_content_type() == "application/json" else raw
                self.assertEqual(response.status, status, result)
                return result
            finally:
                conn.close()
                thread.join(timeout=10)

    def create(self, lines=("项目第一句。", "项目第二句。", "项目第三句。"), **options):
        project = self.request("/api/projects", "POST", {"title": "原版", "lines": list(lines), **options}, 201)
        return project, f"/api/projects/{project['id']}"

    def build(self, route, **options):
        with patch.object(audio, "demo_segments", side_effect=stub_segments) as synth:
            project = self.request(route + "/build-audio", "POST", options)
        self.assertEqual(synth.call_count, 1)
        return project

    def take(self, project):
        return self.store.directory(project["id"]) / "audio" / "builds" / project["build_id"]

    def wait_job(self, job_id):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            result = self.request(f"/api/jobs/{job_id}")
            if result["state"] != "running":
                return result
            time.sleep(0.01)
        self.fail(f"job {job_id} did not finish")

    def test_settings_read_write_mask_and_legacy_fallback(self):
        self.fixture.joinpath(".env.minimax").write_text(f'export MINIMAX_API_KEY="{MINIMAX}"\n', encoding="utf-8")
        self.assertEqual(settings.load_settings(self.path)["writing_engine"], "fast")
        public = self.request("/api/settings")
        self.assertEqual(public["minimax_key_masked"], "sk-***1234")
        self.assertEqual(public["trend_keywords"], director.DEFAULT_KEYWORDS)
        self.assertIn("available_bgm", public)
        self.assertNotIn("minimax_api_key", public)
        public = self.request("/api/settings", "PATCH", {
            "minimax_api_key": "", "llm_api_key": LLM, "default_style": "复古报刊",
            "trend_keywords": [" AI ", "ai", "加班"]})
        self.assertEqual(public["minimax_key_masked"], "sk-***1234")
        self.assertEqual(public["llm_key_masked"], "sk-***5678")
        self.assertEqual(public["trend_keywords"], ["AI", "加班"])
        self.assertNotIn(LLM, json.dumps(public))
        self.assertNotIn("llm_api_key", public)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(settings.load_settings(self.path)["llm_api_key"], LLM)
        self.assertEqual(self.request("/api/director/trends")["keywords"], ["AI", "加班"])
        self.assertEqual(self.create()[0]["style"], "复古报刊")
        self.request("/api/settings", "PATCH", {"default_style": "不存在", "llm_api_key": "discard"}, 400)
        self.request("/api/settings", "PATCH", {"llm_api_key": "sk-***5678", "minimax_api_key": " "})
        self.assertEqual(settings.load_settings(self.path)["llm_api_key"], LLM)
        self.assertEqual(settings.load_settings(self.path)["minimax_api_key"], MINIMAX)
        public = self.request("/api/settings", "PATCH", {"clear_minimax_key": True, "clear_llm_key": True})
        self.assertFalse(public["has_minimax_key"] or public["has_llm_key"])
        self.assertEqual(settings.load_settings(self.path)["minimax_api_key"], "")

    def test_settings_connections_and_custom_bgm(self):
        draft = self.fixture / "jianying"
        draft.mkdir()
        track = write_wav(self.fixture / "我的配乐.wav")
        public = self.request("/api/settings", "PATCH", {
            "llm_api_key": LLM, "minimax_api_key": MINIMAX, "jianying_drafts_dir": str(draft),
            "custom_bgm_list": [str(track)]})
        self.assertTrue(public["jianying_dir_exists"])
        self.assertEqual(public["custom_bgm_list"], [str(track)])
        self.assertIn(str(track), [entry["path"] for entry in public["available_bgm"]])

        endpoint = "/api/settings/test-connection"
        for target in ("jianying", "minimax", "llm"):
            self.assertTrue(self.request(endpoint, "POST", {"target": target})["ok"])
        with patch.object(settings.shutil, "which", return_value="/stub/codex"), patch.object(
                settings.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as cli:
            self.assertTrue(self.request(endpoint, "POST", {"target": "codex"})["ok"])
        self.assertEqual(cli.call_args.args[0], ["/stub/codex", "--version"])
        with patch.object(director, "urlopen", side_effect=lambda *_args, **_kwargs: chat_response("OK")) as opener:
            result = self.request(endpoint, "POST", {"target": "llm", "check_live": True})
        self.assertTrue(result["ok"])
        self.assertEqual(result["checked"], "live")
        self.assertEqual(opener.call_count, 1)
        self.request(endpoint, "POST", {"target": "unknown"}, 400)

        _, route = self.create(bgm=str(track))
        self.assertEqual(self.build(route)["bgm"], str(track))
        public = self.request("/api/settings", "PATCH", {"custom_bgm_list": []})
        self.assertNotIn(str(track), [entry["path"] for entry in public["available_bgm"]])
        self.request("/api/settings", "PATCH", {"custom_bgm_list": ["https://fixture.invalid/music.wav"]}, 400)

    def test_lobby_patch_duplicate_and_delete(self):
        original, route = self.create()
        project = self.request(route, "PATCH", {"title": "重命名", "mode": "suibian", "style": "霓虹赛博"})
        self.assertEqual((project["title"], project["mode"], project["style"], project["status"]),
                         ("重命名", "suibian", "霓虹赛博", "draft"))
        self.request(route, "PATCH", {"style": "未知画风"}, 400)
        self.request(route, "PATCH", {"mode": "未知模式"}, 400)
        self.request(route, "PATCH", {"status": "未知状态"}, 400)
        self.build(route, voice_source="free")
        original = self.request(route + "/lock-audio", "POST", {})
        archived = self.request(route, "PATCH", {"status": "archived"})
        self.assertEqual((archived["status"], archived["audio_status"]), ("archived", "audio_locked"))
        clone = self.request(route + "/duplicate", "POST",
                             {"title": "B 版", "style": "复古报刊", "keep_audio": True}, 201)
        self.assertNotEqual(clone["id"], original["id"])
        self.assertNotEqual(clone["build_id"], original["build_id"])
        self.assertEqual((clone["title"], clone["style"], clone["mode"], clone["status"]),
                         ("B 版", "复古报刊", "suibian", "audio_ready"))
        for key in ("cues", "lines", "duration", "alignment", "voice_source"):
            self.assertEqual(clone[key], original[key])
        for name in ("audio_preview.wav", "line_0.wav"):
            self.assertEqual((self.take(original) / name).read_bytes(), (self.take(clone) / name).read_bytes())
        timeline = (self.take(clone) / "timeline.js").read_text(encoding="utf-8")
        self.assertIn('window.TL.title = "B 版"', timeline)
        self.assertEqual(self.request(clone["preview_url"])[:4], b"RIFF")
        manifest = json.loads((self.take(clone) / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(Path(manifest["voiceover"]).is_relative_to(self.take(clone)))
        no_audio = self.request(route + "/duplicate", "POST", {"keep_audio": False}, 201)
        self.assertIsNone(no_audio["build_id"])
        self.assertEqual(no_audio["lines"], original["lines"])
        self.assertEqual(self.request(route, "PATCH", {"status": "published"})["status"], "published")
        self.request("/api/projects/episode-06?api_version=2", "DELETE", status=400)
        self.assertTrue(self.request("/api/projects/episode-06")["sample"])
        self.assertTrue(self.request(route, "DELETE")["ok"])
        self.request(route, status=404)
        self.assertFalse(self.store.directory(original["id"]).exists())
        self.assertEqual(self.request(clone["preview_url"])[:4], b"RIFF")

    def test_read_only_sample_can_be_copied_into_an_editable_project(self):
        route = "/api/projects/episode-06"
        sample = self.request(route)
        copy = self.request(route + "/duplicate", "POST",
                            {"title": "样例的复古报刊副本", "style": "复古报刊", "keep_audio": False}, 201)
        self.assertNotEqual(copy["id"], sample["id"])
        self.assertEqual((copy["status"], copy["style"], copy["voice_source"]), ("draft", "复古报刊", "demo_tts"))
        self.assertIsNone(copy["bgm"])
        self.assertIsNone(copy["preview_url"])
        self.assertEqual(self.request(route), sample)
        self.request(route, "PATCH", {"style": "复古报刊"}, 409)
        updated = self.request(f"/api/projects/{copy['id']}", "PUT", {"lines": ["副本的第一句台词。"]})
        self.assertEqual(updated["lines"][0]["text"], "副本的第一句台词。")

    def test_smart_split_global_and_project(self):
        _, route = self.create()
        result = self.request("/api/script/smart-split", "POST", {"text": SCRIPT})
        self.assertEqual(result, self.request(route + "/smart-split", "POST", {"text": SCRIPT}))
        lines = result["lines"]
        self.assertEqual("".join(line["text"] for line in lines), SCRIPT)
        self.assertGreater(len(lines), 4)
        self.assertGreater(result["est_duration_sec"], 10)
        self.assertEqual(self.request(route)["lines"][0]["text"], "项目第一句。")
        for line in lines:
            self.assertLessEqual(len(line["text"]), 18)
            self.assertTrue(1 <= len(line["emphasis"]) <= 2, line)
            for term in line["emphasis"]:
                self.assertIn(term, line["text"])
                self.assertNotIn(term[0], "了的以在把被")
        self.assertIn("两行字", [word for line in lines for word in line["emphasis"]])
        self.assertIn("打字", [line["sfx"] for line in lines])
        self.request("/api/script/smart-split", "POST", {"text": SCRIPT, "max_chars": True}, 400)

    def test_rebuild_one_line_reuses_other_segments_and_refreshes_timing(self):
        _, route = self.create()
        old = self.build(route)
        self.request(route + "/lock-audio", "POST", {})
        with patch.object(audio, "demo_segments", side_effect=stub_segments) as synth:
            replacement = self.request(route + "/lines/1/rebuild-audio", "POST", {
                "text": "单句重配后的台词。", "voice_source": "free"})
        new = replacement["project"]
        self.assertEqual(synth.call_count, 1)
        self.assertEqual([row["text"] for row in synth.call_args.args[0]], ["单句重配后的台词。"])
        self.assertEqual(new["status"], "audio_ready")
        self.assertGreater(new["duration"], old["duration"])
        self.assertGreater(new["cues"][2]["start"], old["cues"][2]["start"])
        self.assertEqual(new["cues"][0], old["cues"][0])
        self.assertEqual(new["cues"][1]["text"], "单句重配后的台词。")
        self.assertEqual(new["alignment"], "segments")
        for index in (0, 2):
            name = f"line_{index}.wav"
            self.assertEqual((self.take(old) / name).read_bytes(), (self.take(new) / name).read_bytes())
        self.assertEqual(self.request(replacement["line_audio_url"]), (self.take(new) / "line_1.wav").read_bytes())
        self.request(route + "/lines/9/rebuild-audio", "POST", {}, 404)
        with patch.object(audio, "demo_segments", side_effect=RuntimeError("fixture failure")):
            self.request(route + "/lines/1/rebuild-audio", "POST", {"text": "不应写入"}, 422)
        self.assertEqual(self.request(route), new)

    def test_rebuild_legacy_audio_and_select_configured_minimax_voice(self):
        _, route = self.create()
        original = self.build(route)
        for index in range(3):
            (self.take(original) / f"line_{index}.wav").unlink()
        settings.update_settings({"minimax_api_key": MINIMAX, "minimax_voice_id": "voice_setting"}, self.path)
        synth = Mock(side_effect=lambda _text, path, _voice_id, _key: write_wav(path, 2))
        with patch.object(audio.runpy, "run_path", return_value={"synth_line": synth}):
            result = self.request(route + "/lines/0/rebuild-audio", "POST", {"voice_source": "minimax"})
        self.assertEqual(synth.call_count, 1)
        self.assertEqual(synth.call_args.args[2:], ("voice_setting", MINIMAX))
        self.assertEqual(result["project"]["voice_source"], "demo_tts")
        self.assertGreater(result["project"]["duration"], original["duration"])

    def test_quick_preview_job_audio_lock_render_and_reuse(self):
        _, route = self.create()
        observed = []

        def snapshot():
            job = self.store.render_jobs[next(iter(self.store.render_jobs))]
            observed.append((job["stage"], job["progress_pct"]))

        original_render_audio = audio.render_audio
        original_lock = server.locked_audio

        def make_audio(*args, **kwargs):
            snapshot()
            return original_render_audio(*args, **kwargs)

        def lock(*args):
            snapshot()
            return original_lock(*args)

        def render(directory, style, aspect, scope, wav, duration, progress_cb, runner):
            snapshot()
            self.assertEqual((style, aspect, scope), ("复古报刊", "9x16", "preview15"))
            self.assertEqual(server.audio_state(server.read_project(directory)), "audio_locked")
            self.assertGreater(duration, 15)
            self.assertTrue(wav.is_file())
            progress_cb(46, "rendering", "模拟渲染")
            snapshot()
            target = directory / "output" / "preview_15s.mp4"
            target.write_bytes(b"stub-preview")
            return target

        def long_voice(rows, directory):
            return [write_wav(directory / f"long_{index}.wav", 6) for index in range(len(rows))]

        with patch.object(audio, "demo_segments", side_effect=long_voice), patch.object(
                server, "render_audio", side_effect=make_audio) as synth, patch.object(
                server, "locked_audio", side_effect=lock), patch.object(server, "render_video_with_audio",
                                                                         side_effect=render):
            job = self.request(route + "/quick-preview", "POST", {"voice_source": "free", "style": "复古报刊"}, 202)
            result = self.wait_job(job["job_id"])
            self.assertEqual(result["state"], "done", result)
            self.assertEqual(observed, [("audio", 25), ("lock", 40), ("render", 50), ("render", 73)])
            self.assertEqual(result["progress_pct"], 100)
            self.assertEqual(result["result"]["project"]["preview15"]["duration"], 15)
            self.assertEqual(self.request(result["result"]["preview_url"]), b"stub-preview")
            reuse = self.request(route + "/quick-preview", "POST", {}, 202)
            self.assertEqual(self.wait_job(reuse["job_id"])["state"], "done")
            self.assertEqual(synth.call_count, 1)
            rebuilt = self.request(route + "/quick-preview", "POST", {"rebuild_audio": True}, 202)
            self.assertEqual(self.wait_job(rebuilt["job_id"])["state"], "done")
            self.assertEqual(synth.call_count, 2)

    def test_quick_preview_job_failure_is_pollable_and_releases_project(self):
        _, route = self.create()
        with patch.object(server, "render_audio", side_effect=RuntimeError(MINIMAX)):
            job = self.request(route + "/quick-preview", "POST", {}, 202)
            result = self.wait_job(job["job_id"])
        self.assertEqual(result["state"], "error")
        self.assertNotIn(MINIMAX, json.dumps(result))
        self.assertEqual(self.request(route, "PATCH", {"title": "失败后仍可编辑"})["title"], "失败后仍可编辑")

    def test_studio_title_and_rewrite_all_engines(self):
        topic = "刚毕业去公司那天我明明已经按时交完手上的所有工作却在下班前被通知全组都要假装加班才能回家"
        options = self.request("/api/director/studio/hooks", "POST", {"topic": topic})
        self.assertTrue(all(len(row["text"]) <= 20 and "假装加班" in row["text"] for row in options["titles"]))
        script = self.request("/api/director/studio/expand", "POST", {
            "topic": topic, "selected_hook": options["hooks"][0], "save_draft": False})
        self.assertTrue(all(word[0] not in "了的以在把被" for row in script["lines"] for word in row["emphasis"]))

        endpoint = "/api/director/studio/rewrite-line"
        line = "值得一提的是，老板下班前才让我们改稿。"
        payload = {"line_text": line, "topic": topic}
        fast = self.request(endpoint, "POST", payload)
        self.assertEqual(fast["engine_used"], "fast")
        self.assertEqual(len({row["text"] for row in fast["candidates"]}), 3)
        self.assertTrue(all("值得一提的是" not in row["text"] for row in fast["candidates"]))

        codex = Mock(return_value={"candidates": fast["candidates"]})
        result = director.rewrite_line(line, topic, engine="codex", codex_runner=codex)
        self.assertEqual(result["engine_used"], "codex")
        self.assertEqual(codex.call_count, 1)

        with patch.object(director, "urlopen") as opener:
            fallback = self.request(endpoint, "POST", {**payload, "engine": "openai_compatible"})
            opener.assert_not_called()
        self.assertEqual(fallback["engine_used"], "fast")
        self.assertIn("fallback_reason", fallback)
        self.request("/api/settings", "PATCH", {
            "writing_engine": "openai_compatible", "llm_api_key": LLM,
            "llm_base_url": "https://fixture.invalid/v1/", "llm_model": "offline-test"})
        with patch.object(director, "urlopen", side_effect=lambda *_args, **_kwargs: chat_response(
                {"candidates": fast["candidates"]})) as opener:
            result = self.request(endpoint, "POST", payload)
        self.assertEqual(result["engine_used"], "openai_compatible")
        req = opener.call_args.args[0]
        self.assertEqual(req.full_url, "https://fixture.invalid/v1/chat/completions")
        self.assertEqual(req.get_header("Authorization"), "Bearer " + LLM)
        self.assertEqual(json.loads(req.data)["model"], "offline-test")
        for failure in (URLError(LLM), ValueError(LLM)):
            with patch.object(director, "urlopen", side_effect=failure):
                fallback = self.request(endpoint, "POST", payload)
            self.assertEqual(fallback["engine_used"], "fast")
            self.assertNotIn(LLM, json.dumps(fallback))

        with patch.object(director, "urlopen", side_effect=[
            chat_response(options), chat_response({"lines": script["lines"]}),
        ]):
            deep_hooks = self.request("/api/director/studio/hooks", "POST", {"topic": topic})
            deep_script = self.request("/api/director/studio/expand", "POST", {
                "topic": topic, "selected_hook": deep_hooks["hooks"][0], "save_draft": False})
        self.assertEqual(deep_hooks["engine_used"], "openai_compatible")
        self.assertEqual(deep_script["engine_used"], "openai_compatible")

    def test_publish_looks_up_settings_for_jianying(self):
        _, route = self.create()
        drafts = self.fixture / "jianying"
        drafts.mkdir()
        settings.update_settings({"jianying_drafts_dir": str(drafts)}, self.path)
        source = self.fixture / "source.mp4"
        source.write_bytes(b"video")
        self.request(route, "PATCH", {"mode": "daily"})
        metadata = {"format": {"duration": "16"}, "streams": [{"codec_type": "video", "duration": "16"}]}
        with patch.object(review_publish, "latest_source", return_value=(source, {"version": "v1"})), patch.object(
                review_publish.suibian, "probe", return_value=metadata), patch.object(
                review_publish, "publish_assets", return_value=(self.fixture, None, [], "脚本", "标题")), patch.object(
                review_publish.jianying, "build_edit", return_value=Mock(tracks={"V2": [], "A2": []})), patch.object(
                review_publish.jianying, "export_project", return_value=self.fixture / "project draft"), patch.object(
                review_publish, "draft_install_receipt", return_value={"state": "installed"}) as receipt:
            result = self.request(route + "/publish", "POST", {"install_to_jianying": True})
        self.assertEqual(result["jianying"]["state"], "installed")
        self.assertEqual(receipt.call_args.args[2], drafts)


if __name__ == "__main__":
    unittest.main()
