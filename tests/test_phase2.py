"""Exercise the phase-two HTTP API and skin scripts without Chrome."""

from array import array
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest

from server import Handler, ProjectStore
from visual_pipeline import EFFECTS, LANDSCAPE_STYLES, RENDERERS, STYLES, prepare_render_bundle


ROOT = Path(__file__).resolve().parents[1]
DURATION = 16.4


def ffmpeg(*args):
    return subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
        capture_output=True, check=True, timeout=30).stdout


class QuietHandler(Handler):
    def log_message(self, *args):
        pass


class MockRenderer:
    def __init__(self):
        self.frame = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.failure = None
        self.commands = []

    def __call__(self, command, on_line):
        self.commands.append(command)

        def option(name):
            return command[command.index(name) + 1]

        assert command[0] == "node" and Path(command[1]) in RENDERERS.values(), command
        assert Path(command[2]).is_file() and option("--format") == "jpeg", command
        if "--stills" in command:
            assert option("--prefix") == "still", command
            for seconds in dict.fromkeys(option("--stills").split(",")):
                target = Path(option("--outdir")) / f"still_静帧_{float(seconds):.2f}s.jpg"
                ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=64x96", "-frames:v", "1", "-update", "1", target)
            return
        assert "--no-audio" in command, command
        on_line("  帧 0010/0020  平均 12 毫秒/帧")
        self.frame.set()
        if not self.release.wait(timeout=8):
            raise RuntimeError("test did not release the renderer")
        if self.failure:
            raise RuntimeError(self.failure)
        if "--to" in command:
            assert option("--from") == "0", command
        duration = option("--to") if "--to" in command else option("--duration")
        ffmpeg("-f", "lavfi", "-i", "testsrc2=s=64x96:r=30", "-t", duration,
               "-an", "-c:v", "libx264", "-color_range", "pc", option("--out"))
        on_line("  帧 0020/0020")


# Run the templates' setup and seek functions against a minimal Canvas stub.
# Pixel rendering and typography are checked by the out-of-sandbox Chrome run.
SKIN_SMOKE = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

class DOMMatrix {
  constructor() { Object.assign(this, { a: 1, b: 0, c: 0, d: 1, e: 0, f: 0 }); }
  transformPoint(point) { return point; }
  translateSelf() { return this; }
  multiplySelf() { return this; }
}

class Path2D {
  arc() {}
  bezierCurveTo() {}
  closePath() {}
  ellipse() {}
  lineTo() {}
  moveTo() {}
  quadraticCurveTo() {}
  rect() {}
  roundRect() {}
}

function canvas() {
  const element = {};
  const gradient = () => ({ addColorStop() {} });
  const image = (w, h) => ({ data: new Uint8ClampedArray(w * h * 4), width: w, height: h });
  const context = new Proxy({
    canvas: element,
    measureText: text => ({ width: String(text).length * 38, actualBoundingBoxAscent: 38, actualBoundingBoxDescent: 8 }),
    createImageData: image,
    getImageData: (x, y, w, h) => image(w, h),
    createLinearGradient: gradient,
    createRadialGradient: gradient,
    getTransform: () => new DOMMatrix(),
  }, { get: (target, key) => target[key] ?? (() => {}) });
  element.getContext = () => context;
  return element;
}

(async () => {
  const entry = process.argv[1];
  const mode = process.argv[2];
  const doc = fs.readFileSync(entry, 'utf8');
  const context = {
    DOMMatrix, Path2D, URLSearchParams,
    document: { getElementById: canvas, createElement: canvas,
      fonts: { load: async () => [], ready: Promise.resolve() } },
    location: { search: '' },
  };
  context.window = context;
  vm.createContext(context);
  for (const [, attrs, inline] of doc.matchAll(/<script([^>]*)>([\s\S]*?)<\/script>/g)) {
    const src = /src="([^"]+)"/.exec(attrs)?.[1];
    vm.runInContext(src ? fs.readFileSync(path.join(path.dirname(entry), src), 'utf8') : inline,
      context, { filename: src || entry });
  }
  await new Promise(setImmediate);
  const tl = context.TL;
  assert.equal(tl.duration, 16.4);
  assert.equal(context.ready, true);
  if (mode === 'phase1') {
    assert.equal(tl.shots[0].keywords[0], '新主题');
    assert.equal(tl.cues[0].text, '新主题');
    assert.equal(tl.mark('新主题'), 0.25);
    assert.equal(tl.markEnd('新主题'), 0.8);
    assert.equal(tl.mark('镜头'), 4);
    assert.equal(tl.marks['新主题'].start, 0.25);
    assert.equal(tl.chars[0].cue, 1);
    assert.equal(tl.chars[0].start, 0.25);
  } else {
    assert.equal(tl.shots.length, 1);
    assert.equal(tl.shots[0].end, 16.4);
    assert.equal(tl.cues.length + tl.highlights.length + tl.emphasis.length, 0);
    assert.equal(Object.keys(tl.marks).length, 0);
  }
  for (const t of [0, 0.33, 1.24, 2.9, 3, 3.2, 6.1, 9, 12, 16.39]) context.seek(t);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""


class PhaseTwoTest(unittest.TestCase):
    def setUp(self):
        self.production_index = (ROOT / "data" / "projects.json").read_bytes()
        state = tempfile.TemporaryDirectory(prefix=".phase2-test-", dir=ROOT)
        self.addCleanup(state.cleanup)
        self.state = Path(state.name)
        self.runner = MockRenderer()
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler, bind_and_activate=False)
        self.addCleanup(self.service.server_close)
        self.addCleanup(self.finish_renderer)
        self.service.store = ProjectStore(self.state, render_runner=self.runner)

    def tearDown(self):
        self.assertEqual((ROOT / "data" / "projects.json").read_bytes(), self.production_index)

    def finish_renderer(self):
        self.runner.release.set()
        deadline = time.monotonic() + 12
        while any(job["state"] == "running" for job in self.service.store.render_jobs.values()):
            self.assertLess(time.monotonic(), deadline, "渲染线程尚未结束")
            threading.Event().wait(0.02)

    def request(self, path, method="GET", data=None, headers=None):
        # Use a real HTTP exchange on a socket pair. Sandbox TCP binding is unnecessary.
        client, worker = socket.socketpair()
        with client, worker:
            thread = threading.Thread(target=self.service.finish_request,
                                      args=(worker, ("127.0.0.1", 0)))
            thread.start()
            connection = http.client.HTTPConnection("127.0.0.1", timeout=20)
            connection.sock = client
            client.settimeout(20)
            try:
                headers = dict(headers or {})
                if data is not None:
                    headers["Content-Type"] = "application/json"
                    data = json.dumps(data, ensure_ascii=False).encode()
                connection.request(method, path, body=data, headers=headers)
                response = connection.getresponse()
                body = response.read()
                if body and response.headers.get_content_type() == "application/json":
                    body = json.loads(body)
                return response.status, response.headers, body
            finally:
                connection.close()
                thread.join(20)

    def create_project(self):
        status, _, project = self.request("/api/projects", "POST", {"title": "阶段二接口自检", "lines": ["新主题"]})
        self.assertEqual(status, 201, project)
        directory = self.service.store.directory(project["id"])
        return project, directory, "/api/projects/" + project["id"]

    def seed_audio(self, project, directory, duration=DURATION, build_id="a" * 32):
        take = directory / "audio" / "builds" / build_id
        take.mkdir(parents=True)
        source = take / "timeline.js"
        source.write_text(f"window.TL = {{ duration: {duration} }};\n", encoding="utf-8")
        ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", duration,
               "-ac", "2", "-c:a", "pcm_s16le", take / "audio_preview.wav")
        self.service.store.save({**project, "status": "audio_ready", "duration": duration, "build_id": build_id})
        audio = directory / "audio"
        if not (audio / "timeline.js").is_symlink():
            (audio / "timeline.js").symlink_to("current/timeline.js")
            (audio / "audio_preview.wav").symlink_to("current/audio_preview.wav")
            (audio / "current").symlink_to(take.relative_to(audio), target_is_directory=True)
        return source

    def wait_for_render(self, route, job):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status, _, body = self.request(route + "/render-status")
            self.assertEqual(status, 200, body)
            self.assertEqual(body["job_id"], job)
            if body["state"] != "running":
                return body
            threading.Event().wait(0.03)
        self.fail("render did not finish")

    def video_info(self, path, seconds):
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True, check=True, timeout=10)
        info = json.loads(result.stdout)
        video, audio = info["streams"]
        self.assertEqual((video["codec_name"], video["pix_fmt"], video["color_range"]), ("h264", "yuv420p", "tv"))
        self.assertEqual(audio["codec_name"], "aac")
        self.assertAlmostEqual(float(info["format"]["duration"]), seconds, delta=0.045)

    def test_styles_and_delete(self):
        status, _, styles = self.request("/api/styles?format=legacy")
        self.assertEqual(status, 200)
        self.assertEqual({style["name"] for style in styles}, {"胡泊电影科普", "复古剪纸", "超现实拼贴", "手绘笔记"})
        for style in styles:
            self.assertTrue(style["description"] and style["scenarios"])
            status, headers, jpeg = self.request(style["preview_url"], headers={"Range": "bytes=0-31"})
            self.assertEqual((status, headers.get_content_type()), (206, "image/jpeg"))
            self.assertTrue(jpeg.startswith(b"\xff\xd8"))
        self.assertEqual(self.request("/media/styles/%2e%2e/server.py")[0], 404)

        project, directory, route = self.create_project()
        self.assertEqual(self.request("/api/projects/episode-06", "DELETE")[0], 409)
        self.assertEqual(self.request(route + "/render-stills", "POST", {})[0], 409)
        self.assertEqual(self.request(route, "DELETE")[0], 200)
        self.assertFalse(directory.exists())
        self.assertEqual(self.request(route)[0], 404)
        self.assertEqual(self.request(route, "DELETE")[0], 404)
        self.assertNotIn(project["id"], self.service.store.project_locks)
        self.assertEqual({item["id"] for item in self.request("/api/projects")[2]}, {"episode-05", "episode-06"})
        indexed = json.loads(self.service.store.index.read_text())
        self.assertTrue(all(item["sample"] for item in indexed))
        self.assertFalse(list(self.service.store.projects_dir.iterdir()))

    def test_bundles_and_timeline_contract(self):
        project, directory, _ = self.create_project()
        audio = directory / "audio"
        source = audio / "timeline.js"
        source.write_text("window.TL = { duration: 16.4 };\n", encoding="utf-8")
        original = source.read_bytes()
        for style in STYLES:
            with self.subTest(style=style, aspect="9x16", mode="minimal"):
                self.check_bundle(directory, style, "9x16", "minimal")
        self.assertEqual(source.read_bytes(), original)

        rows = [{"id": 7, "keywords": ["新主题"], "text": "新主题", "characters": [
            {"text": word, "start": start, "end": end}
            for word, start, end in [("新", 0.25, 0.4), ("主", 0.4, 0.6), ("题", 0.6, 0.8)]
        ]}]
        shots = [{"id": 7 + i, "start": i * 3, "end": min((i + 1) * 3, DURATION),
                  "title": f"新分镜 {i + 1}"} for i in range(6)]
        timeline = {"duration": DURATION, "title": project["title"], "shots": shots,
                    "cues": [{"line_id": 7, "text": "新主题", "start": 0.25, "end": 0.8}],
                    "marks": {"新主题": [0.25, 0.8], "镜头": {"start": 4, "end": 5}},
                    "highlights": ["新主题"], "emphasis": ["新主题"]}
        (audio / "manifest.json").write_text(json.dumps({"shots": rows}), encoding="utf-8")
        source.write_text("window.TL = " + json.dumps(timeline) + ";", encoding="utf-8")
        for aspect in RENDERERS:
            for style in STYLES:
                if aspect == "16x9" and style not in LANDSCAPE_STYLES:
                    continue
                with self.subTest(style=style, aspect=aspect, mode="phase1"):
                    self.check_bundle(directory, style, aspect, "phase1")
        self.assertEqual(source.read_text(encoding="utf-8"), "window.TL = " + json.dumps(timeline) + ";")

    def check_bundle(self, directory, style, aspect, mode):
        index, renderer = prepare_render_bundle(directory, style, aspect)
        self.assertEqual(index, directory / "render" / f"{style}_{aspect}" / "index.html")
        self.assertEqual(renderer, RENDERERS[aspect])
        width, height = (1080, 1920) if aspect == "9x16" else (1920, 1080)
        self.assertIn(f'width="{width}" height="{height}"', index.read_text())
        self.assertEqual((index.parent / EFFECTS.name).read_bytes(), EFFECTS.read_bytes())
        self.assertTrue((index.parent / "timeline.js").is_file())
        result = subprocess.run(
            ["node", "-e", SKIN_SMOKE, str(index), mode], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_render_stairs_and_publish_versions(self):
        project, directory, route = self.create_project()
        source = self.seed_audio(project, directory)
        self.assertEqual(self.request(route + "/render-status")[2]["state"], "idle")
        self.assertEqual(self.request(route + "/render-stills", "POST", {"style": "../escape"})[0], 400)
        self.assertEqual(self.request(route + "/render-video", "POST", {"scope": "invalid"})[0], 400)
        status, _, result = self.request(route + "/render-stills", "POST", {"style": "手绘笔记", "aspect": "16x9"})
        self.assertEqual(status, 200, result)
        stills = result["stills"]
        self.assertEqual([frame["time"] for frame in stills], [2.95, 8.53, 13.94])
        for frame in stills:
            status, headers, jpg = self.request(frame["url"])
            self.assertEqual((status, headers.get_content_type()), (200, "image/jpeg"))
            self.assertTrue(jpg.startswith(b"\xff\xd8"))
        self.assertEqual(self.request(route)[2]["style"], "手绘笔记")
        self.assertEqual(self.request(route)[2]["aspect"], "16x9")
        self.assertEqual(self.request(route + "/render-status")[2]["stills"], stills)

        self.runner.release.clear()
        status, _, job = self.request(route + "/render-video", "POST", {"scope": "preview15"})
        self.assertEqual(status, 202, job)
        self.assertRegex(job["job_id"], r"^[a-f0-9]{32}$")
        self.assertTrue(self.runner.frame.wait(5))
        active = self.request(route + "/render-status")[2]
        self.assertEqual((active["state"], active["scope"], active["stage"], active["progress_pct"]),
                         ("running", "preview15", "rendering", 48))
        self.assertIn("10/20", active["message"])
        self.assertEqual(self.request(route, "DELETE")[0], 409)
        self.assertEqual(self.request(route, "PUT", {"style": "超现实拼贴"})[0], 409)
        self.assertEqual(self.request(route + "/render-video", "POST", {"scope": "full"})[0], 409)
        self.runner.release.set()
        opening = self.wait_for_render(route, job["job_id"])
        self.assertEqual((opening["state"], opening["progress_pct"], opening["preview15_duration"]), ("done", 100, 15))
        self.assertEqual(opening["versions"], [])
        self.assertTrue(opening["preview15_url"])
        preview_file = directory / "output" / "preview_15s.mp4"
        self.video_info(preview_file, 15)
        self.assertEqual(self.request(opening["preview15_url"], headers={"Range": "bytes=0-99"})[0], 206)
        pcm = array("h", ffmpeg("-ss", "14.4", "-i", preview_file, "-t", "0.6",
                                "-f", "s16le", "-ac", "1", "-ar", "8000", "pipe:1"))
        early = sum(abs(sample) for sample in pcm[:400]) / 400
        late = sum(abs(sample) for sample in pcm[-400:]) / 400
        self.assertGreater(early, 500)
        self.assertLess(late, early * 0.3)

        for number, style in [(1, "手绘笔记"), (2, "超现实拼贴")]:
            status, _, job = self.request(route + "/render-video", "POST", {"scope": "full", "style": style})
            self.assertEqual(status, 202, job)
            complete = self.wait_for_render(route, job["job_id"])
            self.assertEqual((complete["state"], complete["scope"], complete["progress_pct"]), ("done", "full", 100))
            self.assertEqual([entry["version"] for entry in complete["versions"]], [f"v{i}" for i in range(1, number + 1)])
            self.assertEqual(complete["versions"][-1]["style"], style)
            self.assertTrue(complete["latest_video_url"].endswith(f"/output/v{number}.mp4"))
            self.assertEqual(self.request(complete["latest_video_url"], "HEAD")[0], 200)
            self.video_info(directory / "output" / f"v{number}.mp4", DURATION)
            if number == 1:
                first_video = (directory / "output" / "v1.mp4").read_bytes()
        self.assertEqual((directory / "output" / "v1.mp4").read_bytes(), first_video)
        self.assertFalse(complete["preview15_url"])
        self.assertEqual(complete["stills"], [])
        self.assertEqual(source.read_text(encoding="utf-8"), f"window.TL = {{ duration: {DURATION} }};\n")

        record = json.loads((directory / "project.json").read_text())
        catalog = json.loads(self.service.store.index.read_text())
        self.assertEqual({version["version"] for version in record["versions"]}, {"v1", "v2"})
        self.assertIn(record, catalog)
        self.service.store = ProjectStore(self.state, render_runner=self.runner)
        after_restart = self.request(route + "/render-status")[2]
        self.assertEqual(after_restart["state"], "idle")
        self.assertEqual(after_restart["versions"], complete["versions"])

        media = complete["latest_video_url"].rsplit("/", 1)[0]
        linked = directory / "output" / "v3.mp4"
        linked.symlink_to(ROOT / "server.py")
        self.assertEqual(self.request(media + "/v3.mp4")[0], 404)
        self.assertEqual(self.request(media + "/%2e%2e/project.json")[0], 404)
        self.assertEqual(self.request(route, "DELETE")[0], 200)
        self.assertEqual(self.request(complete["latest_video_url"])[0], 404)
        self.assertEqual(self.request(stills[0]["url"])[0], 404)

    def test_short_preview_and_failed_rerender(self):
        project, directory, route = self.create_project()
        self.seed_audio(project, directory, duration=3.2)
        status, _, job = self.request(route + "/render-video", "POST", {"scope": "preview15"})
        self.assertEqual(status, 202)
        complete = self.wait_for_render(route, job["job_id"])
        self.assertEqual(complete["preview15_duration"], 3.2)
        output = directory / "output" / "preview_15s.mp4"
        self.video_info(output, 3.2)
        original = output.read_bytes()
        self.runner.failure = "模拟渲染失败"
        status, _, job = self.request(route + "/render-video", "POST", {"scope": "preview15"})
        self.assertEqual(status, 202)
        failure = self.wait_for_render(route, job["job_id"])
        self.assertEqual((failure["state"], failure["error"]), ("error", self.runner.failure))
        self.assertEqual(failure["preview15_url"], complete["preview15_url"])
        self.assertEqual(output.read_bytes(), original)
        self.assertEqual(list(output.parent.iterdir()), [output])


if __name__ == "__main__":
    unittest.main()
