"""Cover layout and exporter contract tests. All Canvas execution takes place in Node vm."""

from html.parser import HTMLParser
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zlib

import cover_pipeline as cover


STYLES = ("胡泊电影科普", "复古剪纸", "超现实拼贴", "手绘笔记", "黑底科技", "立体卡通", "扁平流程图", "复古报刊", "霓虹赛博")
LAYOUTS = ("ip_buddy", "impact_poster", "editorial_card", "minimal_apple")
LONG_TITLE = "今天下班前三秒老板突然进了门我把电脑又打开只为说清这件事"


class StageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.canvases = []
        self.scripts = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        if tag == "canvas":
            self.canvases.append(dict(attrs))
        if tag == "script":
            self.in_script = True
            self.scripts.append("")

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.scripts[-1] += data


# No browser, external packages or catch-all Proxy methods. Tone down any chance
# of a false positive: include font overhang, reject invalid geometry and compare
# the complete draw sequence both on load and after an explicit seek.
VM = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(0, 'utf8');
const window = {};
let trace = [], text = [];
const stack = [];
const state = {font:'10px sans-serif', fillStyle:'#000', strokeStyle:'#000', lineWidth:1,
  globalAlpha:1, textBaseline:'alphabetic', textAlign:'start', direction:'inherit'};
const ctx = {...state};
function mark(name, args) {
  assert(args.every(Number.isFinite), name+' got non-finite coordinates');
  trace.push([name, args, ctx.globalAlpha, ctx.fillStyle, ctx.strokeStyle, ctx.lineWidth]);
}
for (const name of ['fillRect','beginPath','moveTo','lineTo','closePath','fill','stroke','arc']) {
  ctx[name] = (...args) => mark(name,args);
}
ctx.createRadialGradient = (...args) => {
  mark('gradient',args);
  return {stops:[], addColorStop(at,color) {
    assert(at>=0 && at<=1 && /^#[0-9a-f]{6}([0-9a-f]{2})?$/i.test(color));
    this.stops.push([at,color]);
  }};
};
ctx.save = () => stack.push(Object.fromEntries(Object.keys(state).map(k=>[k,ctx[k]])));
ctx.restore = () => { assert(stack.length); Object.assign(ctx,stack.pop()); };
ctx.measureText = value => {
  const size = Number(/([\d.]+)px/.exec(ctx.font)[1]);
  let width = 0;
  for (const ch of value) width += size*(ch===' ' ? .33 : /[MW]/.test(ch) ? .97 : ch<'\x80' ? .54 : 1);
  return {width, actualBoundingBoxLeft:size*.04, actualBoundingBoxRight:width+size*.03,
    actualBoundingBoxAscent:size*.84, actualBoundingBoxDescent:size*.18};
};
ctx.fillText = (value,x,y) => {
  assert.equal(ctx.textBaseline,'alphabetic');
  assert.equal(ctx.textAlign,'left');
  const m=ctx.measureText(value);
  const box=[x-m.actualBoundingBoxLeft,y-m.actualBoundingBoxAscent,
    x+m.actualBoundingBoxRight,y+m.actualBoundingBoxDescent];
  assert(box.every(Number.isFinite));
  assert(box[0]>=90 && box[2]<=990 && box[1]>=155 && box[3]<=1485, JSON.stringify([value,box]));
  text.push({value,box,font:ctx.font});
  trace.push(['text',value,x,y,ctx.font,ctx.fillStyle]);
};
const document = {getElementById(id) {
  assert.equal(id,'stage');
  return {getContext(type) { assert.equal(type,'2d'); return ctx; }};
}};
const sandbox = vm.createContext({window,document});
vm.runInContext(source,sandbox,{timeout:4000});
assert.equal(window.__READY__,true);
assert.equal(typeof window.seek,'function');
assert(!stack.length);
const initial=JSON.stringify(trace);
trace=[]; text=[];
vm.runInContext('window.seek(0)',sandbox,{timeout:4000});
assert.equal(JSON.stringify(trace),initial);
assert(!stack.length);
console.log(JSON.stringify(text));
"""


class CoverTests(unittest.TestCase):
    def draw(self, html):
        page = StageParser()
        page.feed(html)
        page.close()
        self.assertEqual(page.canvases, [{"id": "stage", "width": "1080", "height": "1920"}])
        self.assertEqual(len(page.scripts), 1)
        for args in (["--check"], ["-e", VM]):
            result = subprocess.run(["node", *args], input=page.scripts[0], text=True,
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr[:4000])
        return json.loads(result.stdout)

    def test_all_24_stages_wrap_28_characters_in_safe_area(self):
        self.assertEqual(len(LONG_TITLE), 28)
        for style in STYLES:
            for layout in LAYOUTS:
                with self.subTest(style=style, layout=layout):
                    html = cover.build_cover_html(LONG_TITLE, "明天见", "片场", style, layout)
                    runs = self.draw(html)
                    title_rows = [r for r in runs if r["value"] in LONG_TITLE]
                    self.assertGreater(len(title_rows), 1)
                    self.assertEqual("".join(r["value"] for r in title_rows), LONG_TITLE)
                    self.assertIn("明天见", [r["value"] for r in runs])
                    self.assertIn("片场", [r["value"] for r in runs])
                    for a, b in zip(title_rows, title_rows[1:]):
                        self.assertLess(a["box"][3], b["box"][1])
                    if layout == "impact_poster":
                        for row in title_rows:
                            self.assertAlmostEqual((row["box"][0]+row["box"][2])/2, 540)
                    else:
                        lefts = {round(r["box"][0], 4) for r in title_rows}
                        self.assertEqual(len(lefts), 1)

    def test_size_shrinks_and_explicit_line_break_is_preserved(self):
        def title_runs(title):
            return [r for r in self.draw(cover.build_cover_html(title))
                    if r["value"] != "系列精选"]

        short = title_runs("明天\n再见")
        long = title_runs(LONG_TITLE)
        self.assertEqual([r["value"] for r in short], ["明天", "再见"])

        def size(run):
            return int(run["font"].split()[1][:-2])

        self.assertGreater(size(short[0]), size(long[0]))

    def test_mixed_copy_is_literal_and_html_file_matches_return(self):
        title = 'AI测评</script>“好用吗？”👩‍💻'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "封面", "stage.html")
            html = cover.build_cover_html(title, output_html_path=path)
            self.assertEqual(path.read_text(encoding="utf-8"), html)
        runs = self.draw(html)
        self.assertEqual("".join(r["value"] for r in runs if r["value"] != "系列精选"), title)
        self.assertTrue(any("👩‍💻" in r["value"] for r in runs))

    def test_layout_metadata_and_invalid_inputs(self):
        layouts = cover.list_cover_layouts()
        self.assertEqual([item["id"] for item in layouts], list(LAYOUTS))
        self.assertEqual([item["name"] for item in layouts], ["IP 双搭档（小D+本人动漫）", "大字报冲击", "杂志封面", "极简留白"])
        layouts[0]["name"] = "临时"
        self.assertEqual(cover.list_cover_layouts()[0]["name"], "IP 双搭档（小D+本人动漫）")
        for kwargs in ({"title": " "}, {"title": "测试", "style": "未知"},
                       {"title": "测试", "layout": "未知"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                cover.build_cover_html(**kwargs)

    @staticmethod
    def png(width=1080, height=1920):
        # A complete 1-bit grayscale PNG. The export test does not need a browser.
        def chunk(kind, data):
            return (struct.pack(">I", len(data)) + kind + data
                    + struct.pack(">I", zlib.crc32(kind + data)))

        header = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
        pixels = bytes(((width + 7)//8 + 1) * height)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))

    def test_mock_renderer_publishes_only_full_png_and_stage(self):
        with tempfile.TemporaryDirectory(prefix="封面 项目 ") as tmp:
            directory = Path(tmp).resolve() / "cover"
            stage = directory / "cover_stage.html"
            image = directory / "cover_9x16.png"
            png = self.png()

            def render(argv, on_line):
                self.assertEqual(argv[:3], ["node", str(cover.RENDERERS["9x16"]), str(stage)])
                self.assertEqual(Path(argv[1]).name, "render_9x16.mjs")
                options = dict(zip(argv[3::2], argv[4::2]))
                self.assertEqual(options["--stills"], "0")
                self.assertEqual(options["--format"], "png")
                self.assertEqual(stage.read_text(encoding="utf-8"),
                                 cover.build_cover_html("今天", "副标题", "系列", "黑底科技", "minimal_apple"))
                out = Path(options["--outdir"])
                (out / (options["--prefix"] + "_静帧_0.00s.png")).write_bytes(png)
                (out / (options["--prefix"] + "_480宽检查.png")).write_bytes(self.png(480, 853))
                on_line("完成")

            info = cover.render_cover_image(tmp, "今天", "副标题", "系列", "黑底科技", "minimal_apple", render)
            self.assertEqual(info, dict(html_path=str(stage), image_path=str(image),
                                        width=1080, height=1920, format="png", title="今天",
                                        subtitle="副标题", badge="系列", style="黑底科技", layout="minimal_apple"))
            self.assertEqual(image.read_bytes(), png)
            self.assertEqual(set(directory.iterdir()), {stage, image})

    def test_failed_rerender_preserves_last_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "cover"
            directory.mkdir()
            stage, image = directory / "cover_stage.html", directory / "cover_9x16.png"
            stage.write_text("previous page", encoding="utf-8")
            image.write_bytes(self.png())

            def wrong_size(argv, on_line):
                out = Path(argv[argv.index("--outdir")+1])
                (out / "cover_静帧_0.00s.png").write_bytes(self.png(480, 853))

            for runner in (lambda *_: None, wrong_size):
                with patch.object(cover, "run_renderer", side_effect=runner) as default:
                    with self.assertRaises(RuntimeError):
                        cover.render_cover_image(tmp, "新标题")
                    default.assert_called_once()
                self.assertEqual(stage.read_text(encoding="utf-8"), "previous page")
                self.assertEqual(image.read_bytes(), self.png())
                self.assertEqual(set(directory.iterdir()), {stage, image})


if __name__ == "__main__":
    unittest.main()
