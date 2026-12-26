"""Exercise the HTTP contract with urllib and a disposable project store."""

import http.client
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError
from urllib.request import HTTPHandler, ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]
PORT = 18899


class ConnectedHTTPHandler(HTTPHandler):
    def __init__(self, connection):
        super().__init__()
        self.connection = connection

    def http_open(self, request):
        def connection_factory(host, **kwargs):
            connection = http.client.HTTPConnection(host, **kwargs)
            connection.sock = self.connection
            return connection

        return self.do_open(connection_factory, request)


class PhaseOneTest(unittest.TestCase):
    def test_project_audio_workflow(self):
        with tempfile.TemporaryDirectory(prefix=".phase1-test-", dir=ROOT) as temporary:
            self.state = Path(temporary)
            command = [sys.executable, "-B", str(ROOT / "server.py"),
                       "--state-dir", temporary, "--port", str(PORT)]
            self.service = subprocess.Popen(command, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.PIPE, text=True)
            self.addCleanup(self.stop_server)
            self.socket_pair = False
            deadline = time.monotonic() + 8
            while True:
                if self.service.poll() is not None:
                    diagnostic = self.service.stderr.read()
                    if "PermissionError" not in diagnostic:
                        self.fail(diagnostic)
                    self.socket_pair = True
                    print("TCP bind denied by sandbox. Testing the HTTP handler over socketpair.")
                    break
                try:
                    self.request("/api/health", timeout=0.2)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        self.fail("Temporary HTTP service did not start")
                    time.sleep(0.05)

            self.assertEqual(self.request("/api/health")[2], {"ok": True, "version": "v1-phase1"})
            for path, marker in (("/", b"project-grid"), ("/app.js", b"/api/projects"),
                                 ("/styles.css", b"#0f1117")):
                status, _, content = self.request(path)
                self.assertEqual(status, 200)
                self.assertIn(marker, content)

            tracks = self.request("/api/bgm-list")[2]
            music = next(track for track in tracks if track["path"].endswith("/Sneaky-Snitch.mp3"))
            self.assertGreater(music["duration"], 100)
            self.assertEqual(music["name"], "Sneaky Snitch")

            samples = self.request("/api/projects")[2]
            self.assertEqual({item["title"] for item in samples}, {
                "第 5 条｜工作沟通为什么非得带情绪", "第 6 条｜活 6 点就干完了为什么装忙"})
            for sample in samples:
                self.assertEqual(sample["status"], "completed")
                self.assertGreater(sample["duration"], 20)
                self.check_range(sample["video_url"])
                self.check_range(sample["poster_url"], 32)
            self.assertEqual(self.request("/media/samples/%2e%2e%2fserver.py")[0], 404)

            lines = [{"text": "活六点就干完了，为什么还要装忙？", "mode": "动画", "keywords": "装忙"},
                     {"text": "先听听这句的节奏。", "mode": "画中画", "sfx_hint": "点击"}]
            status, _, project = self.request("/api/projects", "POST", {"title": "声音先行接口自检", "lines": lines})
            self.assertEqual(status, 201)
            self.assertEqual((project["aspect"], project["style"], project["mode"]), ("9x16", "复古剪纸", "daily"))
            project_dir = self.state / "projects" / project["id"]
            route = "/api/projects/" + project["id"]
            self.assertEqual(self.request(route)[2]["lines"][0]["text"], lines[0]["text"])
            self.assertEqual(self.request(route + "/lock-audio", "POST", {})[0], 409)
            self.assertEqual(self.request(route + "/build-audio", "POST", {"voice_source": "uploaded"})[0], 409)
            self.assertEqual(self.request(route, "PUT", {"lines": lines, "bgm": music["path"]})[0], 200)
            script = (project_dir / "分镜脚本表.md").read_text()
            self.assertIn("| 序号 | 口播台词 | 镜头模式 | 画风或画面描述 | 重点词 | 音效提示 |", script)
            self.assertIn("| 2 | 先听听这句的节奏。 | 画中画 |", script)

            status, _, preview = self.request(route + "/build-audio", "POST",
                                              {"voice_source": "demo_tts", "bgm": music["path"]})
            self.assertEqual(status, 200, preview)
            self.assertEqual(preview["status"], "audio_ready")
            self.assertEqual(preview["alignment"], "segments")
            self.assertEqual([cue["text"] for cue in preview["cues"]], [line["text"] for line in lines])
            self.assertEqual(preview["cues"][0]["start"], 0)
            self.assertEqual(preview["cues"][0]["end"], preview["cues"][1]["start"])
            self.assertAlmostEqual(preview["cues"][-1]["end"], preview["duration"], places=5)
            self.assertGreater(preview["duration"], 2)
            audio = project_dir / "audio"
            for artifact in ("timeline.js", "字幕.srt", "manifest.json", "vo_stem.wav", "bgm_stem.wav",
                             "sfx_stem.wav", "audio_preview.wav"):
                self.assertGreater((audio / artifact).stat().st_size, 0, artifact)
            manifest = json.loads((audio / "manifest.json").read_text())
            self.assertTrue(Path(manifest["voiceover"]).is_file())
            self.assertEqual(manifest["bgm"], music["path"])
            self.assertEqual(manifest["shots"][1]["sfx_hint"], "点击")
            self.assertTrue(json.loads((audio / "sfx_timeline.json").read_text())["events"][0]["path"])
            self.assertGreater((audio / "audio_preview.wav").stat().st_size, 1024)
            self.assertTrue(self.check_range(preview["preview_url"]).startswith(b"RIFF"))
            self.assertEqual(self.request(preview["preview_url"], headers={"Range": "bytes=-19"})[2],
                             (audio / "audio_preview.wav").read_bytes()[-19:])
            self.assertEqual(self.request(preview["preview_url"], headers={"Range": "bytes=999999999-"})[0], 416)
            self.assertEqual(self.request(preview["preview_url"], "HEAD")[0], 200)
            self.assertEqual(self.request(preview["preview_url"].replace("audio_preview.wav", "../project.json"))[0], 404)
            self.assertEqual(self.request("/api/projects")[2][0]["id"], project["id"])
            print(f"demo_tts + Sneaky-Snitch: {preview['duration']:.6f}s, {len(preview['cues'])} cues")
            self.assertEqual(self.request(route + "/lock-audio", "POST", {})[2]["status"], "audio_locked")
            self.assertEqual(self.request(route, "PUT", {"lines": ["修改已锁定台词"]})[0], 409)
            self.assertEqual(json.loads((project_dir / "project.json").read_text())["status"], "audio_locked")
            self.assertEqual(self.request(route)[2]["status"], "audio_locked")

            voice = (audio / "vo_stem.wav").read_bytes()
            _, _, uploaded_project = self.request("/api/projects", "POST", {"title": "录音对轴自检", "lines": lines})
            route = "/api/projects/" + uploaded_project["id"]
            audio = self.state / "projects" / uploaded_project["id"] / "audio"
            upload = route + "/upload-voice"
            self.assertEqual(self.request(upload, "POST", voice, {"X-Filename": "original.wav"})[0], 201)
            self.assertEqual((audio / "uploaded_voice.wav").read_bytes(), voice)
            self.assertEqual(self.request(upload, "POST", b"invalid", {"X-Filename": "invalid.wav"})[0], 422)
            self.assertEqual((audio / "uploaded_voice.wav").read_bytes(), voice)
            boundary = "audio-boundary"
            part = (b"--audio-boundary\r\nContent-Disposition: form-data; name=\"file\"; filename=\"voice.wav\"\r\n"
                    b"Content-Type: audio/wav\r\n\r\n" + voice + b"\r\n--audio-boundary--\r\n")
            self.assertEqual(self.request(upload, "POST", part, {
                "Content-Type": f"multipart/form-data; boundary={boundary}"})[0], 201)
            status, _, aligned = self.request(route + "/build-audio", "POST", {"voice_source": "uploaded"})
            self.assertEqual(status, 200, aligned)
            self.assertIn(aligned["alignment"], {"energy_dp", "whisper"})
            self.assertEqual(len(aligned["cues"]), 2)
            self.assertNotEqual(preview["preview_url"], aligned["preview_url"])
            self.check_range(aligned["preview_url"])
            self.assertEqual(self.request(route, "PUT", {"lines": ["换一句台词"]})[2]["status"], "draft")
            self.assertEqual(self.request(route + "/lock-audio", "POST", {})[0], 409)
            self.stop_server()

    def stop_server(self):
        if self.service.poll() is None:
            self.service.terminate()
            try:
                self.service.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.service.kill()
                self.service.wait()
        self.service.stderr.close()

    def request(self, path, method="GET", data=None, headers=None, timeout=120):
        headers = dict(headers or {})
        if isinstance(data, dict):
            headers["Content-Type"] = "application/json"
            data = json.dumps(data, ensure_ascii=False).encode()
        request = Request(f"http://127.0.0.1:{PORT}{path}", data=data, headers=headers, method=method)
        if not self.socket_pair:
            return self.read_response(build_opener(ProxyHandler({})), request, timeout)
        client, worker = socket.socketpair()
        with client, worker, subprocess.Popen(
            [sys.executable, "-B", __file__, "--handle-request", str(self.state), str(worker.fileno())],
            pass_fds=(worker.fileno(),), stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True,
        ) as process:
            worker.close()
            client.settimeout(timeout)
            try:
                response = self.read_response(build_opener(ProxyHandler({}), ConnectedHTTPHandler(client)),
                                              request, timeout)
                diagnostic = process.communicate(timeout=timeout)[1]
            except BaseException:
                if process.poll() is None:
                    process.kill()
                process.communicate()
                raise
            if process.returncode != 0:
                self.fail(diagnostic)
            return response

    @staticmethod
    def read_response(opener, request, timeout):
        try:
            result = opener.open(request, timeout=timeout)
        except HTTPError as exc:
            result = exc
        with result:
            content = result.read()
            if content and result.headers.get_content_type() == "application/json":
                content = json.loads(content)
            return result.code, result.headers, content

    def check_range(self, path, length=1024):
        status, headers, content = self.request(path, headers={"Range": f"bytes=0-{length - 1}"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertTrue(headers["Content-Range"].startswith(f"bytes 0-{length - 1}/"))
        self.assertEqual(len(content), length)
        return content


def handle_request(state, fd):
    sys.path.insert(0, str(ROOT))
    from server import Handler, ProjectStore
    from http.server import ThreadingHTTPServer

    with ThreadingHTTPServer(("127.0.0.1", PORT), Handler, bind_and_activate=False) as service:
        service.store = ProjectStore(Path(state))
        with socket.socket(fileno=fd) as connection:
            service.finish_request(connection, ("127.0.0.1", 0))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--handle-request"]:
        handle_request(sys.argv[2], int(sys.argv[3]))
    else:
        unittest.main()
