"""Offline publishing and still-export contracts. No test launches a browser."""
import copy
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zlib

import repurpose_pipeline as pipeline


class Markup(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.content = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.content.append(data)


VM = r"""
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(0, 'utf8');
const window = {};
const trace = [];
const ctx = {
  fillRect(x,y,w,h) {
    assert([x,y,w,h].every(Number.isFinite));
    assert(x>=0 && y>=0 && x+w<=1080 && y+h<=1440);
    trace.push([this.fillStyle,x,y,w,h]);
  },
  measureText(text) {
    const size = Number(this.font.match(/(\d+)px/)[1]);
    return {width:Array.from(text).length * size};
  },
  fillText(text,x,y) {
    const width = this.measureText(text).width;
    const size = Number(this.font.match(/(\d+)px/)[1]);
    assert(text.length && x>=0 && y>=0 && x+width<=1080 && y+size<=1440);
    trace.push([text,this.font,this.fillStyle,x,y]);
  }
};
const document = {getElementById(id) {
  assert.equal(id,'stage');
  return {getContext(type) { assert.equal(type,'2d'); return ctx; }};
}};
const sandbox = vm.createContext({window,document});
vm.runInContext(source,sandbox,{timeout:2000});
assert.equal(window.__READY__, true);
assert(trace.length>6);
const initial = trace.splice(0);
vm.runInContext('window.seek(0)',sandbox,{timeout:2000});
assert.deepEqual(trace,initial);
process.stdout.write(JSON.stringify(trace));
"""


def png(width, height):
    # Mark the first pixel row black, the rest of the native page white,
    # and all rows below 1440 black. A centre crop or resize changes this pattern.
    def chunk(kind, content):
        return (struct.pack(">I", len(content)) + kind + content
                + struct.pack(">I", zlib.crc32(kind + content)))

    rows = [b"\0" + bytes([255 if 0 < y < 1440 else 0]) * width for y in range(height)]
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


class RepurposeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="分发 工坊 ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.path = self.root / "repurpose" / "repurpose_pack.json"
        self.project = dict(project_dir=self.root, title="下班前的最后一条消息", mode="daily",
                            style="复古剪纸", lines=[
                                {"text": "电脑刚合上，", "speaker": "小陈"},
                                {"text": "群里又来了一条消息。", "speaker": "小陈", "keywords": "群里、消息"},
                                {"text": "这份周报明天再改。", "speaker": "组长", "keywords": ["周报"]},
                                "我把电脑放回包里。", "到站的时候，天还亮着。"])
        # Any accidental default renderer call fails before spawning a process.
        blocked = patch.object(pipeline, "run_renderer", side_effect=AssertionError("禁止启动 Chrome"))
        blocked.start()
        self.addCleanup(blocked.stop)

    def pack(self, **options):
        return pipeline.build_repurpose_pack(self.project, **options)

    def test_fast_pack_matches_disk_and_source(self):
        before = copy.deepcopy(self.project)
        pack = self.pack(engine="fast")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), pack)
        self.assertEqual(self.project, before)
        self.assertEqual(pack["engine_used"], "fast")
        xhs = pack["xiaohongshu"]
        self.assertLessEqual(len(xhs["title"]), 20)
        self.assertGreaterEqual(len(set(xhs["hashtags"])), 5)
        self.assertLessEqual(len(xhs["hashtags"]), 8)
        self.assertTrue(all(re.fullmatch(r"#\w+", tag) for tag in xhs["hashtags"]))
        self.assertIn("#周报", xhs["hashtags"])
        self.assertIn("小陈：“电脑刚合上，群里又来了一条消息。”", xhs["body"])
        self.assertIn("？", xhs["body"].split("\n\n")[-1])
        slides = xhs["slides"]
        self.assertEqual([s["type"] for s in slides], ["cover"] + ["point"]*(len(slides)-2) + ["ending"])
        self.assertEqual([s["index"] for s in slides], list(range(1, len(slides)+1)))
        self.assertIn(len(slides), (4, 5, 6))
        article = pack["wechat_article"]
        self.assertTrue(all(article.values()))
        self.assertIn("## ", article["markdown"])
        self.assertIn("到站的时候，天还亮着。", article["inline_html"])
        self.assertIn(len(pack["social_thread"]["thread_posts"]), (3, 4))
        self.assertLessEqual(len(pack["social_thread"]["single_post"]), 260)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_short_and_long_inputs_and_store_project_id(self):
        del self.project["project_dir"]
        self.project["id"] = "a1" * 16
        self.project["title"] *= 10
        with patch.object(pipeline, "PROJECTS", self.root):
            for line in ("窗外下雨了。", "到了下班的时间" * 200):
                self.project["lines"] = [line]
                pack = self.pack(engine="fast")
                self.assertTrue((self.root / self.project["id"] / "repurpose/repurpose_pack.json").is_file())
                self.assertEqual(len(pack["xiaohongshu"]["slides"]), 4)
                self.assertLessEqual(len(pack["xiaohongshu"]["title"]), 20)
                self.assertIn(line, pack["wechat_article"]["markdown"])
                for post in [pack["social_thread"]["single_post"], *pack["social_thread"]["thread_posts"]]:
                    self.assertLessEqual(len(post), 260)
                    self.assertLessEqual(sum(1 if ord(c) < 0x1100 else 2 for c in post), 280)
            self.project["id"] = "../elsewhere"
            with self.assertRaises(ValueError):
                self.pack(engine="fast")

    def test_invalid_input_preserves_pack(self):
        self.pack(engine="fast")
        saved = self.path.read_bytes()
        self.project["lines"] = []
        with self.assertRaises(ValueError):
            self.pack(engine="fast")
        self.assertEqual(self.path.read_bytes(), saved)

    def test_codex_and_compatible_engines_with_fallbacks(self):
        fast = self.pack(engine="fast")
        raw = copy.deepcopy(fast)
        raw["wechat_article"]["title"] = "群聊里的下班时间"
        raw["wechat_article"]["inline_html"] = "<script>ignored()</script>"

        def runner(argv, **kwargs):
            self.assertIn("下班前的最后一条消息", kwargs["input"])
            self.assertEqual(argv[argv.index("-m")+1], "gpt-6.2-astra")
            self.assertEqual(argv[argv.index("-c")+1], 'service_tier="fast"')
            return raw

        for engine in ("codex", "openai_compatible"):
            with self.subTest(engine=engine), patch.object(
                    pipeline.director, "_llm_completion", return_value=json.dumps(raw)) as completion:
                pack = self.pack(engine=engine, codex_runner=runner,
                                 llm_config=dict(base_url="https://example.invalid", api_key="your_api_key", model="demo"))
                self.assertEqual(pack["engine_used"], engine)
                self.assertEqual(pack["wechat_article"]["title"], raw["wechat_article"]["title"])
                self.assertNotIn("ignored()", pack["wechat_article"]["inline_html"])
                self.assertEqual(completion.call_count, int(engine == "openai_compatible"))
        for args in (dict(engine="codex", codex_runner=lambda *a, **kw: {}),
                     dict(engine="codex", codex_runner=self._timeout),
                     dict(engine="openai_compatible", llm_config={})):
            with self.subTest(engine=args["engine"]):
                pack = self.pack(**args)
                self.assertEqual(pack["engine_used"], "fast")
                self.assertTrue(pack["fallback_reason"])
                self.assertEqual(pack["xiaohongshu"], fast["xiaohongshu"])
                self.assertEqual(json.loads(self.path.read_bytes()), pack)

    @staticmethod
    def _timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("codex", 30)

    def test_inline_html_has_only_styled_safe_elements(self):
        self.project["lines"].append('原句有 <script>alert(1)</script> & <img src=x onerror="bad">。')
        article = self.pack(engine="fast")["wechat_article"]
        parsed = Markup(article["inline_html"])
        seen = set()
        for tag, attrs in parsed.tags:
            self.assertIn(tag, ("section", "h1", "h2", "p", "strong", "blockquote"))
            self.assertEqual(set(attrs), {"style"})
            self.assertIn("color:", attrs["style"])
            seen.add(tag)
        self.assertTrue({"section", "h1", "h2", "p", "blockquote"} <= seen)
        self.assertIn("<script>alert(1)</script>", "".join(parsed.content))
        self.assertNotIn("<script", article["inline_html"])

    def test_eight_palettes_all_card_types_node_check_and_vm_seek(self):
        slides = self.pack(engine="fast")["xiaohongshu"]["slides"]
        self.assertEqual(len(pipeline.SKINS), 9)
        for style, skin in pipeline.SKINS.items():
            for original in (slides[0], slides[1], slides[-1]):
                with self.subTest(style=style, kind=original["type"]):
                    slide = dict(original, heading="文字</script>还在", bullets=["📷" + "长句" * 24])
                    html = pipeline.build_xhs_slide_html(slide, style, len(slides))
                    page = Markup(html)
                    self.assertEqual([a for tag, a in page.tags if tag == "canvas"],
                                     [{"id":"stage", "width":"1080", "height":"1440"}])
                    self.assertEqual([a for tag, a in page.tags if tag == "script"], [{}])
                    script, = re.findall(r"<script>(.*?)</script>", html, re.S)
                    for args in (["--check"], ["-e", VM]):
                        proc = subprocess.run(["node", *args], input=script, text=True,
                                              capture_output=True, timeout=10)
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                    runs = json.loads(proc.stdout)
                    self.assertIn([skin.ground, 0, 0, 1080, 1440], runs)
                    self.assertIn("文字</script>还在", "".join(str(row[0]) for row in runs))

    def test_mock_export_batch_crop_rerender_and_failure(self):
        slides = self.pack(engine="fast")["xiaohongshu"]["slides"]
        native = png(1080, 1440)
        portrait = png(1080, 1920)
        seen = []

        def render(argv, on_line):
            self.assertEqual(argv[:2], ["node", str(pipeline.RENDERERS["9x16"])])
            opts = dict(zip(argv[3::2], argv[4::2]))
            self.assertEqual((opts["--stills"], opts["--format"]), ("0", "png"))
            prefix = opts["--prefix"]
            seen.append(prefix)
            self.assertIn('height="1440"', Path(argv[2]).read_text(encoding="utf-8"))
            path = Path(opts["--outdir"], prefix + "_静帧_0.00s.png")
            path.write_bytes(portrait if prefix == "slide_01" else native)

        def export(slides, renderer):
            return [Path(p) for p in pipeline.render_xhs_slides(self.root, slides, renderer=renderer)]

        paths = export(slides, render)
        self.assertEqual(seen, [f"slide_{n:02}" for n in range(1, 7)])
        directory = self.root / "repurpose/slides"
        self.assertEqual(paths, [directory / (name + ".png") for name in seen])
        self.assertEqual(set(directory.iterdir()), set(paths))
        self.assertTrue(all(p.read_bytes() == native for p in paths[1:]))
        gray = subprocess.run(["ffmpeg", "-v", "error", "-i", str(paths[0]), "-pix_fmt", "gray",
                               "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
        self.assertEqual(gray, bytes(1080) + bytes([255]) * 1080 * 1439)
        saved = {p.name:p.read_bytes() for p in paths}
        def fail(argv, on_line):
            if argv[argv.index("--prefix")+1] == "slide_03":
                raise RuntimeError("mock renderer stopped")
            render(argv, on_line)
        with self.assertRaises(RuntimeError):
            export(slides, fail)
        self.assertEqual(saved, {p.name:p.read_bytes() for p in directory.iterdir()})
        short = [*slides[:3], dict(slides[-1], index=4)]
        paths = export(short, render)
        self.assertEqual(len(paths), 4)
        self.assertEqual(set(directory.iterdir()), set(paths))


if __name__ == "__main__":
    unittest.main()
