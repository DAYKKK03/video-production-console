"""Turn a studio script into an offline-capable, three-platform publishing pack."""

from dataclasses import asdict
import fcntl
from html import escape
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile

import director_pipeline as director
from cover_pipeline import SKINS
from visual_pipeline import RENDERERS, run_renderer


PROJECTS = Path(__file__).resolve().parent / "projects"
_WIDTH, _HEIGHT = 1080, 1440


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("文案须为非空文字")
    return value.strip()


def _short(text, limit):
    if len(text) <= limit:
        return text
    # Prefer an entire clause to a cut in the middle of a word or thought.
    clauses = re.split(r"(?<=[，,。！？!?；;：:])", text)
    prefix = ""
    for clause in clauses:
        if len(prefix + clause) > limit:
            break
        prefix += clause
    if len(prefix.strip()) >= limit // 3:
        return prefix.rstrip("，,；;：: ")
    return text[:limit - 1].rstrip() + "…"


def _post(text):
    # X weights CJK characters more heavily. Reserve room for an ellipsis.
    text = _short(text, 260)
    weight = 0
    for index, char in enumerate(text):
        weight += 1 if ord(char) < 0x1100 else 2
        if weight > 278:
            return _short(text, index)
    return text


def _groups(items, count):
    count = min(count, len(items))
    return [items[i * len(items) // count:(i + 1) * len(items) // count]
            for i in range(count)]


def _script(project):
    """Reassemble consecutive subtitle fragments, retaining dialogue speakers."""
    rows = project.get("lines")
    if not isinstance(rows, list):
        raise ValueError("项目缺少台词列表")
    turns = []
    keywords = []
    for row in rows:
        if isinstance(row, str):
            row = {"text": row}
        if not isinstance(row, dict):
            raise ValueError("台词行格式无效")
        value = row.get("text", "")
        if not isinstance(value, str):
            raise ValueError("台词须为文字")
        value = " ".join(value.split())
        if not value:
            continue
        speaker = (row.get("speaker") or "").strip()
        words = row.get("keywords") or row.get("emphasis") or []
        if isinstance(words, str):
            words = re.split(r"[、，,；;|\s]+", words)
        keywords.extend(w for w in words if isinstance(w, str) and w in value)
        if turns and speaker == turns[-1][0] and turns[-1][1].endswith(("，", ",", "：", ":", "、")):
            turns[-1][1] += value
        else:
            turns.append([speaker, value])
    if not turns:
        raise ValueError("至少需要一句口播台词")
    return [f"{who}：“{line}”" if who else line for who, line in turns], keywords


def _tags(keywords, kit, title, lines):
    context = title + " ".join(lines)
    candidates = []
    candidates.extend(director._extract_content_tags(context))
    for pattern, terms in (
        ("职场|下班|老板|加班|周报|同事", ("职场日常", "职场沟通", "打工人")),
        ("烘焙|面团|烤箱", ("家庭烘焙", "烘焙笔记")),
        ("露营|徒步|登山", ("户外生活", "户外经验")),
    ):
        if re.search(pattern, context):
            candidates.extend(terms)
    candidates.extend(re.findall(r"[《「]([^《》「」]{2,12})[》」]", context))
    candidates.extend(tag for tag in kit["hashtags"] if tag in ("小D随变剧", "AI短剧"))
    # Subtitle emphasis includes spoken fragments. Prefer repeated terms and
    # title keywords, then short topic words over phrases lifted from dialogue.
    topics = {word for word in keywords if re.fullmatch(r"[\w-]{2,12}", word)
              and not re.search(r"^(?:我|你|他|她|您|这|那)|(?:了|吗|呢|吧|着|过)$", word)}
    candidates.extend(sorted(topics, key=lambda w: (w not in title, -context.count(w),
                                                    len(w), keywords.index(w))))
    candidates.extend(kit["hashtags"])
    candidates.extend(("干货分享", "实用技巧", "话题讨论"))
    tags = []
    for word in candidates:
        clean = "".join(ch for ch in word if ch.isalnum())
        if clean in director.SKINS:
            continue
        tag = "#" + clean
        if 3 <= len(tag) <= 25 and tag not in tags:
            tags.append(tag)
        if len(tags) == 6:
            break
    return tags


def _join(lines):
    return "".join(line if i == 0 or lines[i-1].endswith(tuple("。！？；，：")) else " " + line
                   for i, line in enumerate(lines))


def _quote_text(line):
    speaker, marker, quote = line.partition("：“")
    return quote.removesuffix("”") if marker else speaker


def _excerpt(group, title):
    """Keep the setting and outcome, plus one concrete middle detail, in order."""
    if len(group) <= 3:
        return group
    middle = group[1:-1]
    detail = director._kit_quote([_quote_text(line) for line in middle], title, 5, 56,
                                 keep_question=True)
    anchor = next((line for line in middle if detail and detail in line), middle[len(middle)//2])
    return [group[0], anchor, group[-1]]


def _fast_pack(title, lines, keywords, mode, style):
    kit = director._fast_publish_kit(title, lines, mode, style)
    headline = title if len(title) <= 20 else kit["cover_headline"]
    question = kit["pinned_comments"][0]
    groups = _groups(lines, 4)
    paragraphs = [_join(_excerpt(group, title)) for group in groups]
    slides = [dict(type="cover", kicker=kit["cover_badge"], heading=headline,
                   bullets=[], footer="向左滑动")]
    sections = []
    for i, group in enumerate(groups):
        quotes = [_quote_text(line) for line in group]
        heading = director._kit_quote(quotes, title, 5, 24, keep_question=True)
        heading = heading or _short(quotes[0], 24)
        bullets = [_short(line, 46) for line in _excerpt(group, title)
                   if _quote_text(line).rstrip("。！？!?") != heading.rstrip("。！？!?")]
        if not bullets and len(quotes[0]) > len(heading) + 2:
            bullets.append(_short(quotes[0], 46))
        slides.append(dict(type="point", kicker=f"摘记 {i + 1:02}", heading=heading,
                           bullets=bullets[:3], footer=headline))
        sections.append(f"## {heading}\n\n" + "\n\n".join(group))
    if len(slides) == 2:
        slides.append(dict(type="point", kicker="换个角度", heading="换成你会怎么做？",
                           bullets=[f"把「{_short(headline, 16)}」放进自己的生活想一想。"], footer=headline))
    slides.append(dict(type="ending", kicker="聊两句", heading=question,
                       bullets=[], footer=headline))
    for index, slide in enumerate(slides, 1):
        slide["index"] = index

    parts = [_post(_join(_excerpt(group, title))) for group in _groups(lines, 3)]
    if len(parts) < 2:
        parts.insert(0, f"聊聊「{headline}」。")
    parts.append(question)
    single = _post(_join(list(dict.fromkeys(_excerpt(lines, title)))))
    return {
        "xiaohongshu": {"title": headline, "body": "\n\n".join([*paragraphs, question]),
                        "hashtags": _tags(keywords, kit, title, lines), "slides": slides},
        "wechat_article": {"title": title, "digest": _short(paragraphs[0], 100),
                           "markdown": f"# {title}\n\n" + "\n\n".join(sections) + f"\n\n> {question}"},
        "social_thread": {"single_post": single, "thread_posts": parts},
    }


_STYLES = {
    "section": "padding:16px 12px;background-color:#ffffff;color:#202124;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;",
    "h1": "margin:12px 0 28px;font-size:27px;line-height:1.45;font-weight:700;color:#171717;",
    "h2": "margin:32px 0 12px;padding-left:12px;border-left:3px solid #b35838;font-size:20px;line-height:1.55;color:#242424;",
    "p": "margin:0 0 16px;font-size:16px;line-height:1.85;letter-spacing:0.4px;color:#343434;",
    "blockquote": "margin:24px 0;padding:12px 16px;background-color:#f6f4f0;border-left:3px solid #b35838;font-size:16px;line-height:1.8;color:#504842;",
    "strong": "font-weight:700;color:#171717;",
}


def _article_html(markdown):
    """Render the pack's Markdown dialect with literal text and local inline styles."""
    blocks = []
    paragraph = []

    def emit(tag, value):
        escaped = escape(value)
        content = re.sub(r"\*\*([^*]+)\*\*", lambda m:
                         f'<strong style="{_STYLES["strong"]}">{m[1]}</strong>', escaped)
        blocks.append(f'<{tag} style="{_STYLES[tag]}">{content}</{tag}>')

    def flush():
        if paragraph:
            emit("p", " ".join(paragraph))
            paragraph.clear()

    for line in markdown.splitlines():
        line = line.strip()
        match = re.match(r"^(#{1,3}|>|[-*]|\d+\.)\s+(.+)", line)
        if not line or match:
            flush()
        if match:
            marker, value = match.groups()
            if marker.startswith("#"):
                emit("h1" if marker == "#" else "h2", value)
            elif marker == ">":
                emit("blockquote", value)
            else:
                emit("p", ("•" if marker in ("-", "*") else marker) + " " + value)
        elif line:
            paragraph.append(line)
    flush()
    return f'<section style="{_STYLES["section"]}">' + "\n".join(blocks) + "</section>"


def _slide(row, index, total):
    kind = "cover" if index == 1 else "ending" if index == total else "point"
    if row["type"] != kind or not isinstance(row["bullets"], list) or len(row["bullets"]) > 3:
        raise ValueError("卡片类型、顺序或要点数无效")
    return {"index": index, "type": kind, "heading": _text(row["heading"]),
            "kicker": _text(row["kicker"]), "bullets": [_text(b) for b in row["bullets"]],
            "footer": _text(row["footer"])}


def _deep_pack(document, source):
    raw = document("把同一份口播稿改写为三个平台的中文成稿",
                   "保留原稿事实和对话归属。输出 xiaohongshu 对象：title（20字内）、body（空行分段，"
                   "以具体问题收尾）、hashtags（5到8个不同的#话题）、slides（4到6张，首张cover，"
                   "中间point，末张ending，每张含index、type、kicker、heading、bullets、footer。"
                   "标题最多28字，每张最多3个46字以内的要点）。wechat_article 对象含 title、digest、"
                   "markdown（用 # 标题、## 小节与自然段，将口语展开成完整文章，可用引用和粗体）。"
                   "social_thread 对象含 single_post 和3到4条不重复的 thread_posts，每帖260字内，"
                   "中文尽量在135字内。只给JSON，正文不用HTML。", source)
    xhs, article, social = (raw[key] for key in ("xiaohongshu", "wechat_article", "social_thread"))
    title, body = _text(xhs["title"]), _text(xhs["body"])
    tags, slides, posts = xhs["hashtags"], xhs["slides"], social["thread_posts"]
    if (len(title) > 20 or not isinstance(tags, list) or not 5 <= len(tags) <= 8
            or not all(isinstance(tag, str) and re.fullmatch(r"#[\w·-]+", tag) for tag in tags)
            or len(set(tags)) != len(tags) or not isinstance(slides, list) or not 4 <= len(slides) <= 6
            or not isinstance(posts, list) or not 3 <= len(posts) <= 4):
        raise ValueError("分发包结构未通过校验")
    markdown = _text(article["markdown"])
    if "\n" not in body or not re.search(r"^##\s+\S", markdown, re.M):
        raise ValueError("缺少笔记分段或文章小节")
    if not re.search(r"[？?]|你|评论|留言", body.splitlines()[-1]):
        body += "\n\n你遇到过类似的情况吗？"
    slides = [_slide(s, i, len(slides)) for i, s in enumerate(slides, 1)]
    posts = [_post(_text(post)) for post in posts]
    if len(set(posts)) != len(posts):
        raise ValueError("线程内容重复")
    return {"xiaohongshu": dict(title=title, body=body, hashtags=tags, slides=slides),
            "wechat_article": dict(title=_text(article["title"]), digest=_text(article["digest"]),
                                   markdown=markdown),
            "social_thread": dict(single_post=_post(_text(social["single_post"])), thread_posts=posts)}


def _output_dir(project_dir):
    directory = Path(project_dir).resolve() / "repurpose"
    if directory.is_symlink():
        raise ValueError("分发目录须位于项目内")
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def build_repurpose_pack(project, engine=None, codex_runner=None, llm_config=None, settings_path=None):
    """Return and atomically save the pack. Use project_dir or the studio projects/<id>."""
    if project.get("project_dir"):
        root = Path(project["project_dir"])
    else:
        key = project.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"[\w-]+", key):
            raise ValueError("项目需要 project_dir 或有效 id")
        root = PROJECTS / key
        if root.is_symlink():
            raise ValueError("项目路径无效")
    engine = director._writing_engine(engine, settings_path)
    if engine not in director.settings_store.ENGINES:
        raise ValueError("未知写作引擎")
    title = " ".join(_text(project.get("title")).split())
    lines, keywords = _script(project)
    mode, style = project.get("mode", "daily"), project.get("style", "复古剪纸")
    source = dict(title=title, lines=lines, keywords=keywords, mode=mode, style=style)
    pack, status = director._engine_result(
        engine, lambda: _fast_pack(title, lines, keywords, mode, style),
        lambda document: _deep_pack(document, source), codex_runner, llm_config, settings_path)
    article = pack["wechat_article"]
    article["inline_html"] = _article_html(article["markdown"])
    pack.update(status)
    path = _output_dir(root) / "repurpose_pack.json"
    director._atomic_write(path, director._json_bytes(pack))
    return pack


_STAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>小红书轮播卡片</title>
<style>*{margin:0;padding:0}html,body,canvas{display:block;width:1080px;height:1440px;overflow:hidden}</style>
</head><body><canvas id="stage" width="1080" height="1440"></canvas>
<script>
(() => {
  'use strict';
  const {slide, total, skin} = __DATA__;
  const ctx = document.getElementById('stage').getContext('2d');
  function rect(x, y, w, h, color) {
    ctx.fillStyle = color;
    ctx.fillRect(x, y, w, h);
  }
  function wrap(text, width) {
    const rows = [];
    let line = '';
    for (const glyph of text) {
      if (glyph === '\\n') {
        rows.push(line);
        line = '';
      } else {
        if (line && ctx.measureText(line + glyph).width > width) {
          rows.push(line.trimEnd());
          line = '';
        }
        line += glyph;
      }
    }
    if (line) rows.push(line);
    return rows;
  }
  function block(text, x, top, width, height, size, minimum, weight, color) {
    let rows, step, count;
    for (; size >= minimum; size -= 2) {
      ctx.font = weight + ' ' + size + 'px ' + skin.font;
      rows = wrap(text, width);
      step = Math.ceil(size * 1.35);
      count = Math.max(1, Math.floor(height / step));
      if (rows.length <= count || size < minimum + 2) break;
    }
    if (rows.length > count) {
      rows.length = count;
      let last = Array.from(rows[count - 1]);
      while (last.length && ctx.measureText(last.join('') + '…').width > width) last.pop();
      rows[count - 1] = last.join('') + '…';
    }
    ctx.fillStyle = color;
    rows.forEach((line, i) => ctx.fillText(line, x, top + i * step));
  }
  function draw() {
    rect(0, 0, 1080, 1440, skin.ground);
    rect(44, 44, 992, 1352, skin.panel);
    ctx.textBaseline = 'top';
    const cover = slide.type === 'cover';
    const ending = slide.type === 'ending';
    rect(92, 100, 12, 38, skin.accent);
    block(slide.kicker, 126, 98, 655, 54, 34, 22, 600, skin.ink);
    block(String(slide.index).padStart(2,'0') + ' / ' + String(total).padStart(2,'0'),
          808, 100, 180, 52, 32, 26, 500, skin.ink);
    rect(92, 170, 896, 2, skin.ink);
    const top = cover ? 288 : ending ? 308 : 232;
    block(slide.heading, 92, top, 888, 405, cover ? 106 : 82, 42, 700, skin.ink);
    let y = 748;
    const slot = Math.min(182, Math.floor(500 / Math.max(1, slide.bullets.length)));
    for (const point of slide.bullets) {
      rect(94, y + 13, 13, 13, skin.accent);
      block(point, 138, y, 834, slot - 18, 43, 28, 400, skin.ink);
      y += slot;
    }
    if (!slide.bullets.length) {
      rect(92, 1102, cover ? 272 : 100, 20, skin.accent);
      rect(92, 1138, cover ? 120 : 220, 5, skin.detail);
    }
    rect(92, 1260, 896, 2, skin.ink);
    block(slide.footer, 92, 1292, 896, 64, 32, 22, 500, skin.ink);
  }
  window.seek = draw;
  window.seek(0);
  window.__READY__ = true;
})();
</script></body></html>"""


def build_xhs_slide_html(slide, style="复古剪纸", total_slides=5):
    """Build a deterministic 1080×1440 Canvas stage, with no external assets."""
    if style not in SKINS:
        raise ValueError("未知卡片画风")
    index = slide.get("index")
    if type(index) is not int or type(total_slides) is not int or not 1 <= index <= total_slides:
        raise ValueError("卡片页码无效")
    data = dict(slide=_slide(slide, index, total_slides), total=total_slides, skin=asdict(SKINS[style]))
    return _STAGE.replace("__DATA__", json.dumps(data).replace("<", r"\u003c"))


def _png_size(path):
    with path.open("rb") as stream:
        header = stream.read(24)
        stream.seek(-12, os.SEEK_END)
        end = stream.read()
    if (header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            or end != b"\x00\x00\x00\x00IEND\xae\x42\x60\x82"):
        raise ValueError("渲染器输出的 PNG 不完整")
    return struct.unpack(">II", header[16:])


def _save_still(still, destination):
    size = _png_size(still)
    if size == (_WIDTH, _HEIGHT):
        still.replace(destination)
        return
    if size != (_WIDTH, 1920):
        raise ValueError(f"静帧尺寸错误：{size}")
    # The shared exporter captures its full 9:16 viewport. The native 3:4 canvas
    # starts at (0,0); crop only unused pixels using the exporter's existing ffmpeg.
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(still),
                    "-vf", "crop=1080:1440:0:0", "-frames:v", "1", str(destination)],
                   check=True, capture_output=True)
    if _png_size(destination) != (_WIDTH, _HEIGHT):
        raise ValueError("静帧裁切尺寸错误")


def render_xhs_slides(project_dir, slides, style="复古剪纸", renderer=None):
    """Render a complete batch and return ordered absolute PNG paths.

    renderer(argv, on_line) follows visual_pipeline.run_renderer. Only this
    explicit export entry point invokes the external renderer.
    """
    total = len(slides)
    if not 4 <= total <= 6:
        raise ValueError("每组轮播需要4至6张卡片")
    pages = []
    for index, slide in enumerate(slides, 1):
        if slide["index"] != index:
            raise ValueError("卡片须按连续页码排列")
        pages.append(build_xhs_slide_html(slide, style, total))
    directory = _output_dir(project_dir) / "slides"
    if directory.is_symlink():
        raise ValueError("轮播目录须位于项目内")
    directory.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        work = Path(tmp)
        outputs = []
        for index, html in enumerate(pages, 1):
            prefix = f"slide_{index:02}"
            stage = work / (prefix + ".html")
            stage.write_text(html, encoding="utf-8")
            (renderer or run_renderer)(["node", str(RENDERERS["9x16"]), str(stage),
                                        "--stills", "0", "--format", "png", "--prefix", prefix,
                                        "--outdir", str(work)], lambda line: None)
            dest = work / (prefix + ".png")
            _save_still(work / (prefix + "_静帧_0.00s.png"), dest)
            outputs.append(dest)
        # Render first; serialize the short publish step and roll back on I/O failure.
        fd = os.open(directory, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            previous = {}
            changed = []
            for path in directory.glob("slide_0[1-6].png"):
                if not path.is_file() or path.is_symlink():
                    raise ValueError("目标图片路径无效")
                previous[path] = work / ("old_" + path.name)
                os.link(path, previous[path])
            try:
                for output in outputs:
                    target = directory / output.name
                    output.replace(target)
                    changed.append(target)
                for stale in previous.keys() - set(changed):
                    stale.unlink()
                    changed.append(stale)
            except BaseException:
                for target in reversed(changed):
                    if target in previous:
                        previous[target].replace(target)
                    else:
                        target.unlink()
                raise
        finally:
            os.close(fd)
    return [str(directory / output.name) for output in outputs]
