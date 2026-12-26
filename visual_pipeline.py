"""Assemble Canvas skins and render stills or mixed videos with the shared renderers."""

from collections import deque
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import quote


ROOT = Path(__file__).resolve().parent
STUDIO = ROOT.parent
ASSETS = STUDIO / "可复用资产库"
PORTRAIT = ROOT / "skins" / "library"
if not (PORTRAIT / "共用" / "render_9x16.mjs").is_file():
    PORTRAIT = ASSETS / "dashi-9x16竖屏母版库"
LANDSCAPE = ROOT / "skins" / "landscape"
if not (LANDSCAPE / "pipeline" / "render.mjs").is_file():
    LANDSCAPE = ASSETS / "dashi-animationstyle"
RENDERERS = {"9x16": PORTRAIT / "共用" / "render_9x16.mjs",
             "16x9": LANDSCAPE / "pipeline" / "render.mjs"}
EFFECTS = PORTRAIT / "共用" / "动效部件.js"
SKIN_PREVIEWS = ROOT / "skins" / "previews"
STYLES = {
    "胡泊电影科普": {
        "slug": "hubo_cinema",
        "tagline": "午夜深炭与琥珀暖金 · 电影级深度科普",
        "description": "影棚实体卡片、3D 透视终端、文献景深高亮与宋体金句四镜切换。",
        "scenarios": "深度科普、AI 方法论、认知拆解、真人口播混剪",
        "preview": SKIN_PREVIEWS / "胡泊电影科普.jpg",
    },
    "复古剪纸": {
        "slug": "retro",
        "tagline": "职场情绪吐槽 · 复古纸艺",
        "description": "皱纸纹理、撞色剪贴与一拍二定格动效。",
        "scenarios": "职场故事、观点对照、反差开场",
        "preview": SKIN_PREVIEWS / "复古剪纸.jpg",
    },
    "超现实拼贴": {
        "slug": "collage",
        "tagline": "把抽象概念变成有反差的拼贴画面",
        "description": "石雕、撕纸与亮色符号组成的纵深拼贴。",
        "scenarios": "概念拆解、知识科普、抽象观点",
        "preview": SKIN_PREVIEWS / "超现实拼贴.jpg",
    },
    "手绘笔记": {
        "slug": "notebook",
        "tagline": "像翻开一本手账，边画边讲",
        "description": "手写标题、马克笔和逐步显现的笔记框。",
        "scenarios": "教程、步骤说明、经验复盘",
        "preview": SKIN_PREVIEWS / "手绘笔记.jpg",
    },
    "黑底科技": {
        "tagline": "用深色界面和光线讲清技术细节",
        "scenarios": "AI 工具、技术原理、功能演示",
    },
    "立体卡通": {
        "tagline": "用立体角色和道具把原理演出来",
        "scenarios": "科学实验、角色故事、产品原理",
    },
    "扁平流程图": {
        "tagline": "用图标和连线把复杂步骤理顺",
        "scenarios": "工作流程、操作教程、前后对比",
    },
    "复古报刊": {
        "tagline": "用老报纸的版面讲事件和观点",
        "scenarios": "热点盘点、行业观察、故事回顾",
    },
    "霓虹赛博": {
        "tagline": "用霓虹城市和数字光效讲未来",
        "scenarios": "虚拟世界、数字人、未来题材",
    },
}
LANDSCAPE_STYLES = frozenset(("胡泊电影科普", "复古剪纸", "超现实拼贴", "手绘笔记"))
SCOPES = ("preview15", "full")
FRAME_PROGRESS = re.compile(r"帧\s+(\d+)\s*/\s*(\d+)")

# The two timeline producers use different shapes for marks. Adapt the project copy
# after the authoring script has executed and before any skin reads it.
TIMELINE_COMPAT = """
((TL, metadata) => {
  const { duration, title, rows, pace, images, line_texts, line_keywords } = metadata;
  const list = value => Array.isArray(value) ? value : [];
  const byId = new Map(list(rows).filter(Boolean).map(row => [row.id, row]));
  const strings = value => list(value).filter(word => typeof word === 'string' && word.trim());
  TL.duration = [TL.duration, window.DURATION, duration].find(value => Number.isFinite(value) && value > 0) || 1;
  TL.title = typeof TL.title === 'string' ? TL.title : title;
  TL.pace = typeof pace === 'string' && pace ? pace : (TL.pace || 'fast');
  TL.images = list(images).map(item => typeof item === 'string' ? item : '');
  const lineTexts = list(line_texts).map(item => typeof item === 'string' ? item : '');
  const lineKeywords = list(line_keywords).map(item => strings(item));
  TL.shots = list(TL.shots).filter(shot => shot && Number.isFinite(shot.start))
    .sort((a, b) => a.start - b.start).map((shot, index, shots) => ({
      ...shot,
      id: shot.id ?? index + 1,
      title: lineTexts[index] || shot.title || TL.title,
      end: shot.end > shot.start ? shot.end : shots[index + 1]?.start ?? TL.duration,
      keywords: (lineKeywords[index] && lineKeywords[index].length) ? lineKeywords[index] : strings(shot.keywords ?? byId.get(shot.id)?.keywords),
      image: (typeof shot.image === 'string' && shot.image) ? shot.image : (TL.images[index] || '')
    }));
  if (!TL.shots.length) TL.shots.push({ id: 1, title: TL.title, start: 0, end: TL.duration, keywords: [] });

  TL.cues = list(TL.cues).filter(cue => cue && typeof cue.text === 'string').map((cue, index) => ({
    ...cue,
    id: cue.id ?? index + 1,
    show: cue.show ?? cue.start ?? 0,
    hide: cue.hide ?? cue.end ?? TL.duration
  }));
  if (!Array.isArray(TL.chars) || !TL.chars.length) {
    const offsets = new Map();
    TL.chars = TL.cues.flatMap(cue => {
      const row = byId.get(cue.line_id);
      const characters = list(row?.characters);
      const offset = row?.text?.indexOf(cue.text, offsets.get(cue.line_id) || 0) ?? -1;
      if (offset < 0 || !characters.length) return [];
      offsets.set(cue.line_id, offset + cue.text.length);
      const start = Array.from(row.text.slice(0, offset)).length;
      return characters.slice(start, start + Array.from(cue.text).length)
        .map(character => ({ ...character, cue: cue.id }));
    });
  }

  TL.emphasis = strings(TL.emphasis);
  TL.highlights = list(TL.highlights).map((item, i) =>
    typeof item === 'string' ? { text: item, role: i === 0 ? 'A' : 'B' } : item
  ).filter(item => item && typeof item.text === 'string' && item.text);
  TL.marks = Object.fromEntries(Object.entries(TL.marks || {}).flatMap(([key, mark]) => {
    const start = Array.isArray(mark) ? mark[0] : mark?.start;
    const end = Array.isArray(mark) ? mark[1] : mark?.end;
    return Number.isFinite(start) ? [[key, { ...mark, start, end: Number.isFinite(end) ? end : start }]] : [];
  }));
  TL.has = key => Object.prototype.hasOwnProperty.call(TL.marks, key);
  TL.mark = key => TL.has(key) ? TL.marks[key].start : 0;
  TL.markEnd = key => TL.has(key) ? TL.marks[key].end : 0;
  TL.cueAt = t => TL.cues.find(cue => t >= cue.show && t < cue.hide) || null;
  window.DURATION = TL.duration;
})(window.TL ||= {}, TIMELINE_METADATA);
"""


def skin_template(style, aspect):
    if aspect == "16x9":
        return LANDSCAPE / "styles" / style / "模板.html"
    if style == "复古剪纸" and not (PORTRAIT / style / "模板_9x16.html").is_file():
        return ROOT / "skins" / "复古剪纸_9x16_模板.html"
    return PORTRAIT / style / "模板_9x16.html"


def list_available_skins():
    skins = []
    for name, style in STYLES.items():
        template = skin_template(name, "9x16")
        skins.append({
            "name": name,
            "tagline": style["tagline"],
            "best_for": style["scenarios"],
            "template_path": os.path.relpath(template, ROOT),
            "exists": template.is_file(),
            "aspects": [aspect for aspect in RENDERERS
                        if (aspect == "9x16" or name in LANDSCAPE_STYLES)
                        and skin_template(name, aspect).is_file()],
            "preview_url": f"/api/styles/{quote(name, safe='')}/preview",
        })
    return skins


def validate_selection(style, aspect):
    if not isinstance(style, str) or style not in STYLES:
        raise ValueError("请选择列表中的画风。")
    if not isinstance(aspect, str) or aspect not in RENDERERS:
        raise ValueError("渲染比例请选择 9:16 竖屏或 16:9 横屏。")
    if (aspect == "16x9" and style not in LANDSCAPE_STYLES) or not skin_template(style, aspect).is_file():
        ratio = "16:9 横屏" if aspect == "16x9" else "9:16 竖屏"
        raise ValueError(f"{style}暂无 {ratio} 母版。")


def read_project(project_dir):
    path = project_dir / "project.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def prepare_render_bundle(project_dir, style, aspect, *, preserve_index=False):
    """Return the local HTML entry point and the read-only renderer path."""
    validate_selection(style, aspect)
    project_dir = Path(project_dir).resolve()
    template = skin_template(style, aspect)

    audio = project_dir / "audio"
    project = read_project(project_dir)
    build_id = project.get("build_id")
    take = audio
    if isinstance(build_id, str) and re.fullmatch(r"[a-f0-9]{32}", build_id):
        take = audio / "builds" / build_id
    if not (take / "timeline.js").is_file():
        take = audio
    source = (take / "timeline.js").read_text(encoding="utf-8-sig")
    manifest = take / "manifest.json"
    rows = json.loads(manifest.read_text(encoding="utf-8")).get("shots", []) if manifest.is_file() else []
    bundle = project_dir / "render" / f"{style}_{aspect}"
    if bundle.resolve() != bundle:
        raise ValueError("渲染工作目录须位于项目内。")
    bundle.mkdir(parents=True, exist_ok=True)
    bundle_assets = bundle / "assets"
    line_images = []
    line_texts = []
    line_keywords = []
    for row in (project.get("lines") or []):
        if isinstance(row, dict):
            line_texts.append(str(row.get("text") or "").strip())
            raw_kw = row.get("keywords") or ""
            if isinstance(raw_kw, str):
                line_keywords.append([w.strip() for w in re.split(r"[、，,；;|]+", raw_kw) if w.strip()])
            elif isinstance(raw_kw, list):
                line_keywords.append([str(w).strip() for w in raw_kw if str(w).strip()])
            else:
                line_keywords.append([])
        else:
            line_texts.append("")
            line_keywords.append([])
        rel = row.get("image", "") if isinstance(row, dict) else ""
        copied = ""
        if isinstance(rel, str) and rel.strip():
            src = (project_dir / rel.strip()).resolve()
            if project_dir in src.parents and src.is_file() and src.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                bundle_assets.mkdir(exist_ok=True)
                dest = bundle_assets / src.name
                shutil.copyfile(src, dest)
                copied = f"assets/{src.name}"
        line_images.append(copied)
    metadata = {"duration": project.get("duration"), "title": project.get("title", ""),
                "rows": rows, "pace": project.get("pace", "fast"), "images": line_images,
                "line_texts": line_texts, "line_keywords": line_keywords}
    with tempfile.TemporaryDirectory(prefix=".bundle-", dir=bundle) as temporary:
        staging = Path(temporary)
        index = bundle / "index.html"
        if preserve_index:
            if index.resolve() != index or not index.is_file():
                raise ValueError("缺少可返修的画风入口。")
        else:
            shutil.copyfile(template, staging / "index.html")
        shutil.copyfile(EFFECTS, staging / EFFECTS.name)
        script = TIMELINE_COMPAT.replace("TIMELINE_METADATA", json.dumps(metadata, ensure_ascii=False))
        (staging / "timeline.js").write_text(source + "\n;\n" + script, encoding="utf-8")
        for path in staging.iterdir():
            path.replace(bundle / path.name)
    return bundle / "index.html", RENDERERS[aspect]


def positive_duration(duration):
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
        raise ValueError("缺少有效的声音时长。")
    return duration


def run_renderer(command, on_line):
    tail = deque(maxlen=10)
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace") as process:
        try:
            for line in process.stdout:
                tail.append(line.strip())
                on_line(line)
        except BaseException:
            process.kill()
            raise
        if process.wait():
            raise RuntimeError("画面渲染失败。\n" + "\n".join(tail))


def render_stills(project_dir, style, aspect, duration, runner=None):
    """Return (JPEG paths, timestamps). An injected runner receives (argv, on_line)."""
    duration = positive_duration(duration)
    times = [round(duration * fraction, 2) for fraction in (0.18, 0.52, 0.85)]
    index, script = prepare_render_bundle(project_dir, style, aspect)
    stills_dir = index.parent / "stills"
    stills_dir.mkdir(exist_ok=True)
    if stills_dir.resolve() != stills_dir:
        raise ValueError("静帧目录须位于项目内。")
    names = [f"still_静帧_{t:.2f}s.jpg" for t in times]
    with tempfile.TemporaryDirectory(prefix=".stills-", dir=index.parent) as temporary:
        staging = Path(temporary)
        (runner or run_renderer)([
            "node", str(script), str(index), "--stills", ",".join(f"{t:.2f}" for t in times),
            "--format", "jpeg", "--outdir", str(staging), "--prefix", "still", "--tmp", str(staging),
        ], lambda line: None)
        paths = [staging / name for name in dict.fromkeys(names)]
        if any(not path.is_file() or not path.stat().st_size for path in paths):
            raise RuntimeError("渲染器未生成全部 3 个时刻的静帧。")
        for path in paths:
            path.replace(stills_dir / path.name)
    return [stills_dir / name for name in names], times


def publish_version(project_dir, staged_video, style, aspect, duration):
    project = read_project(project_dir)
    versions = project.get("versions", [])
    output = project_dir / "output"
    names = [entry["version"] for entry in versions] + [path.stem for path in output.glob("v*.mp4")]
    number = max((int(name[1:]) for name in names if re.fullmatch(r"v[1-9][0-9]*", name)), default=0) + 1
    version = f"v{number}"
    target = output / f"{version}.mp4"
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    entry = {"version": version, "filename": target.name, "style": style, "aspect": aspect,
             "duration": duration, "build_id": project.get("build_id"), "created_at": now}
    record = staged_video.parent / "project.json"
    updated = {**project, "updated_at": now, "versions": [*versions, entry]}
    record.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # A version name is immutable, even if an existing file has no catalog entry.
    os.link(staged_video, target)
    try:
        record.replace(project_dir / "project.json")
    except OSError:
        target.unlink()
        raise
    return target


def render_video_with_audio(project_dir, style, aspect, scope, audio_wav, duration, progress_cb=None, runner=None,
                            *, preserve_index=False, no_subtitle=False):
    """Render and publish an MP4. Progress callbacks receive (percent, stage, message)."""
    if scope not in SCOPES:
        raise ValueError("渲染范围须为 preview15 或 full。")
    duration = positive_duration(duration)
    project_dir = Path(project_dir).resolve()
    audio_wav = Path(audio_wav).resolve()
    if not audio_wav.is_file():
        raise ValueError("找不到当前声音小样。")
    preview = scope == "preview15"
    end = min(15.0, duration) if preview else duration
    report = progress_cb or (lambda percent, stage, message: None)
    report(1, "preparing", "正在组装画风和声音时间轴")
    index, script = prepare_render_bundle(project_dir, style, aspect, preserve_index=preserve_index)
    output = project_dir / "output"
    output.mkdir(exist_ok=True)
    if output.resolve() != output:
        raise ValueError("成片目录须位于项目内。")

    def on_line(line):
        frame = FRAME_PROGRESS.search(line)
        if frame:
            current, total = map(int, frame.groups())
            if total:
                report(min(93, 3 + (90 * current // total)), "rendering", f"画面帧 {current}/{total}")

    with tempfile.TemporaryDirectory(prefix=".video-", dir=output) as temporary:
        staging = Path(temporary)
        silent = staging / "silent.mp4"
        command = ["node", str(script), str(index), "--format", "jpeg", "--no-audio",
                   "--duration", str(duration), "--out", str(silent), "--tmp", str(staging)]
        if no_subtitle:
            command.append("--no-subtitle")
        if preview:
            command += ["--from", "0", "--to", f"{end:g}"]
        report(3, "rendering", "正在启动画面渲染")
        (runner or run_renderer)(command, on_line)
        silent_nosub = staging / "silent_无字幕.mp4"
        if no_subtitle and silent_nosub.is_file() and silent_nosub.stat().st_size:
            silent = silent_nosub
        if not silent.is_file() or not silent.stat().st_size:
            raise RuntimeError("渲染器未生成无声画面。")

        report(95, "muxing", "正在封装画面与声音")
        staged_video = staging / "mixed.mp4"
        audio_filter = "apad"
        if preview:
            fade = min(0.4, end)
            audio_filter += f",afade=t=out:st={end - fade:.9f}:d={fade:.9f}"
        result = subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", str(silent), "-i", str(audio_wav), "-map", "0:v:0", "-map", "1:a:0",
            "-vf", "scale=out_range=tv,format=yuv420p", "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "18", "-color_range", "tv", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-colorspace", "bt709", "-af", audio_filter, "-c:a", "aac", "-b:a", "192k",
            "-t", f"{end:.9f}", "-shortest", "-movflags", "+faststart", str(staged_video),
        ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
        if result.returncode or not staged_video.is_file() or not staged_video.stat().st_size:
            raise RuntimeError("FFmpeg 音画封装失败。\n" + result.stderr[-1600:])
        report(99, "saving", "正在保存成片")
        if not preview:
            return publish_version(project_dir, staged_video, style, aspect, end)
        target = output / "preview_15s.mp4"
        staged_video.replace(target)
        return target
