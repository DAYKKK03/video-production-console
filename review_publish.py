"""Persist review marks, execute revision orders and prepare local publish packages."""

import base64
import binascii
from dataclasses import replace
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid

from audio_pipeline import CORE, STUDIO
import settings_store
import visual_pipeline


# Both sibling modules use ordinary imports and the exporter uses dataclasses.
# Keep their directory read-only, including when Python is started without -B.
sys.path.insert(0, str(CORE))
_previous_bytecode = sys.dont_write_bytecode
sys.dont_write_bytecode = True
try:
    import jianying_exporter as jianying
    import suibian_guard as suibian
finally:
    sys.dont_write_bytecode = _previous_bytecode
    sys.path.pop(0)

DISPATCH_SCRIPT = STUDIO / "可复用资产库" / "脚本模板" / "dispatch_codex.sh"
EXAMPLE = CORE.parent / "assets"
BADGE_ASSET = EXAMPLE / suibian.BADGE_NAME
BADGE_SECONDS = 3
PENDING = "待修改"
CONFIRMED = "已确认"
REVISION_ACTIVE = {"dispatching_codex", "rerendering"}
REVISION_IDLE = {"state": "idle", "progress_pct": 0, "message": "", "error": None, "job_id": None}
VERSION_FILE = re.compile(r"v[1-9][0-9]*\.mp4")
JPEG_PREFIX = "data:image/jpeg;base64,"
SAMPLE_ASSETS = {}


def local_path(path):
    if path.resolve() != path:
        raise ValueError("项目产物须位于项目目录内。")
    return path


def atomic_write(path, data):
    local_path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def review_file(project_dir):
    directory = Path(project_dir).absolute()
    if directory.name in SAMPLE_ASSETS:
        return directory.parent.parent / "data" / "sample_reviews" / (directory.name + ".json")
    return directory / "reviews.json"


def decode_thumbnail(thumbnail):
    if not thumbnail:
        return b""
    if not isinstance(thumbnail, str) or len(thumbnail) > 200_000 or not thumbnail.startswith(JPEG_PREFIX):
        raise ValueError("批注缩略图须为 JPEG，编码后最多 200 KB。")
    try:
        data = base64.b64decode(thumbnail[len(JPEG_PREFIX):], validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("批注缩略图编码无效。") from exc
    if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
        raise ValueError("批注缩略图的 JPEG 格式无效。")
    return data


def normalize_reviews(notes):
    if not isinstance(notes, list) or len(notes) > 160:
        raise ValueError("批注须为数组，最多 160 条。")

    def string(value, limit, required=False):
        if (not isinstance(value, str) or len(value) > limit or (required and not value.strip())
                or any(ord(char) < 32 and char not in "\t\r\n" for char in value)):
            raise ValueError("批注文字字段无效或超过长度限制。")
        return value.strip()

    normalized = []
    ids = set()
    for note in notes:
        if not isinstance(note, dict):
            raise ValueError("每条批注须为对象。")
        note_id = string(note.get("id"), 80, True)
        if note_id in ids:
            raise ValueError("批注 ID 重复。")
        ids.add(note_id)
        seconds, frame = note.get("time_sec"), note.get("frame")
        if (type(seconds) not in (int, float) or not 0 <= seconds <= 86400
                or type(frame) is not int or not 0 <= frame <= 10_000_000):
            raise ValueError("批注时间或帧号无效。")
        boxes = note.get("boxes", [])
        if not isinstance(boxes, list) or len(boxes) > 12:
            raise ValueError("画面区域须为数组，最多 12 个框。")
        regions = []
        for box in boxes:
            keys = ("x", "y", "w", "h")
            if not isinstance(box, dict) or any(type(box.get(key)) not in (int, float) for key in keys):
                raise ValueError("画面区域须包含数值 x、y、w、h。")
            x, y, w, h = (box[key] for key in keys)
            if not (0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 and 0 < h <= 1
                    and x + w <= 1.000001 and y + h <= 1.000001):
                raise ValueError("画面区域应处于视频画幅内。")
            regions.append({key: box[key] for key in keys})
        tags = note.get("tags", [])
        if not isinstance(tags, list) or len(tags) > 12:
            raise ValueError("批注标签须为数组。")
        status = note.get("status", PENDING)
        if status in ("pending", PENDING):
            status = PENDING
        elif status in ("confirmed", CONFIRMED):
            status = CONFIRMED
        else:
            raise ValueError("批注状态须为待修改或已确认。")
        is_global = note.get("is_global", "全局问题" in tags)
        if type(is_global) is not bool:
            raise ValueError("全局批注标记须为布尔值。")
        thumbnail = note.get("thumbnail", "")
        decode_thumbnail(thumbnail)
        if not isinstance(thumbnail, str):
            raise ValueError("批注缩略图须为文字。")
        normalized.append({
            "id": note_id, "time_sec": seconds, "frame": frame,
            "timecode": string(note.get("timecode"), 32, True), "boxes": regions,
            "region_text": string(note.get("region_text", ""), 2400),
            "tags": list(dict.fromkeys(string(tag, 32, True) for tag in tags)),
            "is_global": is_global, "text": string(note.get("text"), 2000, True),
            "status": status, "thumbnail": thumbnail,
            "version_label": string(note.get("version_label"), 80, True),
        })
    return normalized


def load_reviews(project_dir):
    path = local_path(review_file(project_dir))
    return normalize_reviews(json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else []


def save_reviews(project_dir, notes):
    normalized = normalize_reviews(notes)
    path = local_path(review_file(project_dir))
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, (json.dumps(normalized, ensure_ascii=False, indent=2) + "\n").encode())
    return normalized


def one_line(value):
    return " ".join(value.split())


def create_revision_order(project_dir, notes=None, *, title="", style=None, aspect=None, source=None):
    directory = Path(project_dir).resolve()
    notes = load_reviews(directory) if notes is None else normalize_reviews(notes)
    pending = sorted((note for note in notes if note["status"] == PENDING),
                     key=lambda note: (not note["is_global"], note["version_label"], note["time_sec"]))
    revisions = local_path(directory / "revisions")
    revisions.mkdir(parents=True, exist_ok=True)
    existing = (re.fullmatch(r"rev_([0-9]+)\.md", path.name) for path in revisions.glob("rev_*.md"))
    number = max((int(match[1]) for match in existing if match), default=0) + 1
    name = f"rev_{number:03d}"
    order = revisions / (name + ".md")
    frame_folder = revisions / (name + "_frames")
    target = directory / "render" / f"{style}_{aspect}" / "index.html" if style and aspect else None
    lines = [f"# {name}｜AI 视频返修单", "", f"项目：{one_line(title) or directory.name}",
             f"待修改：{len(pending)} 条", ""]
    if source:
        lines += [f"当前完整成片：{source}", ""]
    if target:
        lines += [f"唯一可修改文件：{target}", "禁止启动 Google Chrome 或其他浏览器。服务会在修改完成后生成完整新版。", ""]
    lines += ["按批注所标版本、时间码和红框逐项修改。坐标以画面左上角为原点，x/y 为起点，w/h 为宽高。",
              "批注只描述画面反馈。保留其他项目文件、成片、声音和时间轴。", ""]
    frames = []
    with tempfile.TemporaryDirectory(prefix=".revision-", dir=revisions) as temp:
        staging = Path(temp)
        for index, note in enumerate(pending, 1):
            scope = "全局问题" if note["is_global"] else "逐帧返修"
            lines += [f"## {index}. {scope} · {one_line(note['version_label'])} · {one_line(note['timecode'])}",
                      f"- 位置：{note['time_sec']:.6f}s，第 {note['frame']} 帧",
                      f"- 标签：{' / '.join(map(one_line, note['tags'])) or '未分类'}",
                      f"- 区域：{one_line(note['region_text']) or '未标注'}"]
            if note["boxes"]:
                coords = (", ".join(f"{key}={box[key]:.2%}" for key in ("x", "y", "w", "h"))
                          for box in note["boxes"])
                lines.append("- 红框坐标：" + " / ".join(coords))
            thumb = decode_thumbnail(note["thumbnail"])
            if thumb:
                filename = f"note_{index:03d}.jpg"
                (staging / filename).write_bytes(thumb)
                frames.append(frame_folder / filename)
                lines += [f"- 带框截图：{frame_folder / filename}",
                          f"  ![批注 {index}]({frame_folder.name}/{filename})"]
            lines += ["- 修改意见：", *("  > " + line for line in note["text"].splitlines()), ""]
        if not pending:
            lines += ["暂无待修改批注。", ""]
        markdown = "\n".join(lines)
        if frames:
            local_path(frame_folder).mkdir()
        try:
            for path in frames:
                (staging / path.name).replace(path)
            atomic_write(order, markdown.encode())
        except Exception:
            if frames:
                shutil.rmtree(frame_folder)
            raise
    return {"path": order, "markdown": markdown, "frames": frames, "pending_count": len(pending)}


def dispatch_revision(project_dir, revision_md):
    result = subprocess.run([str(DISPATCH_SCRIPT), str(project_dir), str(revision_md)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=1800)
    if result.returncode:
        raise RuntimeError("Codex 派发失败。\n" + (result.stderr or result.stdout)[-1800:])


def run_auto_revision(project_dir, revision_md, style, aspect, audio_wav, duration, *,
                      update, dispatcher=None, render_runner=None):
    directory = Path(project_dir).resolve()
    visual_pipeline.validate_selection(style, aspect)
    index = local_path(directory / "render" / f"{style}_{aspect}" / "index.html")
    original = index.read_bytes()
    try:
        update(state="dispatching_codex", progress_pct=10, message="Codex 正在修改画风入口")
        (dispatcher or dispatch_revision)(directory, revision_md)
        local_path(index)
        if not index.is_file() or index.read_bytes() == original:
            raise RuntimeError("Codex 未修改目标画风入口。")

        def progress(percent, stage, message):
            update(progress_pct=35 + int(percent * 0.64), message=message)

        update(state="rerendering", progress_pct=35, message="正在重渲完整成片")
        return visual_pipeline.render_video_with_audio(
            directory, style, aspect, scope="full", audio_wav=audio_wav, duration=duration,
            progress_cb=progress, runner=render_runner, preserve_index=True)
    except Exception:
        if index.is_symlink():
            index.unlink()
        atomic_write(index, original)
        raise


def latest_source(project_dir, project):
    if project.get("sample"):
        path = Path(project["video_path"])
        if path.is_file():
            return path, {"version": "v1", "duration": project.get("duration"),
                          "style": project["style"], "aspect": project["aspect"]}
    else:
        root = Path(project_dir).resolve()
        for entry in reversed(project.get("versions", [])):
            filename = entry.get("filename", "")
            if VERSION_FILE.fullmatch(filename):
                path = local_path(root / "output" / filename)
                if path.is_file():
                    return path, entry
    raise ValueError("项目还没有可用的完整成片。")


def publish_assets(directory, project, entry):
    if project.get("sample"):
        sample_name, stems = SAMPLE_ASSETS[project["id"]]
        source = STUDIO / sample_name
        script = source / "script-approved.md"
        approved = script.read_text(encoding="utf-8") if script.is_file() else ""
        approved_title = re.search(r"发布标题\*\*：`([^`]+)`", approved)
        lines = re.findall(r"^\d+\. `([^`]+)`", approved, re.M)
        take = source / "音频后期" / stems
        srt = EXAMPLE / "剪映手动分轨包" / "字幕.srt" if project["id"] == "episode-06" else None
        timing = source / "音频后期" / "vo_lines" / "clean_v3" / "timeline_v3.json"
        cues = [{"start": item["vo_start_sec"], "end": item["vo_end_sec"], "text": item["text"]}
                for item in json.loads(timing.read_text(encoding="utf-8"))["lines"]] if timing.is_file() else []
        return take, srt, cues, "\n".join(lines), approved_title[1] if approved_title else project["title"]

    take = directory / "audio"
    build = entry.get("build_id")
    if isinstance(build, str) and re.fullmatch(r"[a-f0-9]{32}", build):
        take = take / "builds" / build
    srt = local_path(take / "字幕.srt")
    manifest = local_path(take / "manifest.json")
    cues = [{"start": item["voice_start"], "end": item["voice_end"], "text": item["text"]}
            for item in json.loads(manifest.read_text(encoding="utf-8")).get("shots", [])] if manifest.is_file() else []
    if not cues and build == project.get("build_id"):
        cues = project.get("cues", [])
    script = "\n".join(item["text"] for item in cues)
    if not script and build == project.get("build_id"):
        script = "\n".join(item["text"] for item in project.get("lines", []))
    if not script and srt.is_file():
        script = "\n".join(item["text"] for item in jianying.read_srt(srt))
    return take, srt, cues, script, project["title"]


def encode_suibian(source, target, metadata, stream, pad_short):
    """Overlay the existing guard badge without its optional Pillow generation step."""
    badge_stream = suibian.media_stream(suibian.probe(BADGE_ASSET), "video")
    width, height = suibian.video_size(stream)
    badge_width, badge_height = suibian.video_size(badge_stream)
    scale = min(1, width / 1080)
    badge_width, badge_height = max(1, round(badge_width * scale)), max(1, round(badge_height * scale))
    x, y = suibian.badge_position(width, height, badge_width, badge_height)
    seconds = suibian.stream_duration(metadata, stream)
    filters = ["setpts=PTS-STARTPTS"]
    if pad_short and seconds < 30:
        # Round the required freeze up by a source frame for fractional rates.
        pad = 30.5 - seconds + float(1 / suibian.video_fps(stream))
        filters.extend((f"tpad=stop_mode=clone:stop_duration={pad:.9f}", "trim=duration=30.5"))
    if width % 2 or height % 2:
        filters.append("pad=ceil(iw/2)*2:ceil(ih/2)*2")
    graph = (f"[0:v:0]{','.join(filters)}[base];[1:v:0]scale={badge_width}:{badge_height}[badge];[base][badge]"
             f"overlay={x}:{y}:enable='lt(t,{BADGE_SECONDS})'[picture]")
    args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", source, "-i", BADGE_ASSET,
            "-filter_complex", graph, "-map", "[picture]"]
    if suibian.media_stream(metadata, "audio"):
        args += ["-map", "0:a:0", "-af", "apad", "-c:a", "aac", "-b:a", "192k", "-shortest"]
    suibian.run_media(*args, "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                     "-movflags", "+faststart", target, capture_output=True, timeout=1800)


def draft_install_receipt(draft, install, draft_root):
    if not install:
        return {"state": "skipped", "message": "剪映草稿已生成，可从项目目录导入。"}
    if draft_root is None:
        return {"state": "manual", "message": "项目内草稿可用。请先设置剪映草稿目录。"}
    root = Path(draft_root).expanduser().resolve()
    try:
        return {"state": "installed", "path": str(jianying.install_draft(draft, root)),
                "message": "已注册到本机剪映专业版草稿箱。"}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        commands = [
            shlex.join(["mkdir", "-p", str(root)]),
            shlex.join(["cp", "-Rn", str(draft), str(root)]),
            shlex.join([sys.executable, "-B", str(CORE / "jianying_exporter.py"),
                        "--register-draft", str(root / draft.name), "--draft-root", str(root)]),
        ]
        return {"state": "manual", "message": f"项目内草稿可用。剪映草稿箱未写入：{exc}", "commands": commands}


def build_publish_package(project_dir, project=None, *, mode="daily", install_to_jianying=False,
                          pad_short=True, draft_root=None, settings_path=None):
    directory = Path(project_dir).resolve()
    project = project if project is not None else visual_pipeline.read_project(directory)
    if mode not in ("daily", "suibian"):
        raise ValueError("发布模式须为 daily 或 suibian。")
    if install_to_jianying and draft_root is None:
        draft_root = settings_store.jianying_path(settings_store.load_settings(settings_path))
    source, entry = latest_source(directory, project)
    metadata = suibian.probe(source)
    stream = suibian.media_stream(metadata, "video")
    if not stream:
        raise ValueError("成片缺少视频流。")
    original_duration = suibian.stream_duration(metadata, stream)
    take, srt, cues, script, title = publish_assets(directory, project, entry)
    title, _, existing_topics = title.partition("#")
    title = one_line(title)
    topics = ("#" + existing_topics.strip()) if existing_topics else "#短视频 #AI视频"
    kit = project.get("publish_kit") if mode == project.get("mode", "daily") else None
    if kit and kit.get("publish_titles") and kit.get("hashtags"):
        title = kit["publish_titles"][0]
        tags = kit["hashtags"]
        if mode == "suibian":
            tags = [tag for tag in tags if tag.replace(" ", "") != suibian.TITLE_TAG.replace(" ", "")]
        topics = " ".join(tags)
    if mode == "suibian":
        topics = f"{suibian.TITLE_TAG} {topics}".strip()
    copy_text = f"{title}\n{topics}"
    publish = local_path(directory / "publish")
    publish.mkdir(parents=True, exist_ok=True)
    video_name = "随变参赛成片.mp4" if mode == "suibian" else "日常发布成片.mp4"
    checklist_name = suibian.CHECKLIST_NAME if mode == "suibian" else "发布文案清单.txt"
    export_id = uuid.uuid4().hex[:8]
    export_dir = publish / f"剪映工程_{mode}_{export_id}"
    results = {}
    with tempfile.TemporaryDirectory(prefix=".publish-", dir=publish) as temp:
        stage = Path(temp)
        video = stage / video_name
        checklist = stage / checklist_name
        if mode == "suibian":
            encode_suibian(source, video, metadata, stream, pad_short)
            rendered = suibian.probe(video)
            video_stream = suibian.media_stream(rendered, "video")
            duration = suibian.stream_duration(rendered, video_stream)
            width, height = suibian.video_size(video_stream)
            hits = suibian.competitor_hits(copy_text + "\n" + script)
            checks = suibian.write_checklist(checklist, f"{title} {topics}", original_duration, duration,
                                             width, height, hits, script, "")
            checklist.write_text(checklist.read_text(encoding="utf-8").replace("前 3.2 秒", "前 3 秒"),
                                 encoding="utf-8")
            for key, label, ok, detail in zip(
                ("duration", "resolution", "competitor_words"), ("时长", "分辨率", "竞品词"), checks,
                (f"{duration:.3f}s，要求至少 30s", f"{width} × {height}，短边至少 720px",
                 "、".join(hits) if hits else "脚本与标题未命中" if script else "缺少脚本文本，请人工补查"),
            ):
                results[key] = {"label": label, "passed": ok, "detail": detail}
            if pad_short and original_duration < 30 and duration < 30.5:
                raise RuntimeError("尾部定格未达到 30.5 秒。")
        else:
            shutil.copyfile(source, video)
            duration = original_duration
            checklist.write_text(f"建议标题\n{title}\n\n建议话题\n{topics}\n", encoding="utf-8")
        stems = {}
        for key, filename in (("vo", "vo_stem.wav"), ("bgm", "bgm_stem.wav"), ("sfx_stem", "sfx_stem.wav")):
            path = local_path(take / filename)
            if path.is_file():
                stems[key] = path
        from_mix = not stems and suibian.media_stream(metadata, "audio") is not None
        if from_mix:
            stems["vo"] = video
        edit = jianying.build_edit(video=video, srt=srt if srt and srt.is_file() else None,
                                  timeline={"cues": cues}, hide_subtitles=True, **stems)
        edit.tracks.pop("V2")  # The overlay is already in the picture. Export five editorial tracks.
        edit.tracks["A2"] = [replace(clip, volume=1.0) for clip in edit.tracks["A2"]]
        if from_mix:
            edit.tracks["A1"] = [replace(clip, name="原片混音") for clip in edit.tracks["A1"]]
        draft_name = re.sub(r"[/\\\x00-\x1f]", "_", title)[:70].strip(" .") or "视频项目"
        draft_name = f"{draft_name}_{entry['version']}_{mode}_{export_id}"
        try:
            draft = jianying.export_project(edit, export_dir, draft_name)
            final_video, final_checklist = local_path(publish / video_name), local_path(publish / checklist_name)
            video.replace(final_video)
            checklist.replace(final_checklist)
        except Exception:
            if export_dir.is_dir():
                shutil.rmtree(export_dir)
            raise

    return {
        "mode": mode, "version": entry["version"], "duration": duration, "checks": results,
        "passed": all(check["passed"] for check in results.values()) if results else None,
        "padded": mode == "suibian" and pad_short and original_duration < 30,
        "copy_text": copy_text, "title": title, "topics": topics,
        "files": {
            "video": str(final_video), "checklist": str(final_checklist), "draft": str(draft),
            "draft_content": str(draft / "draft_content.json"), "fcpxml": str(export_dir / "工程导出.fcpxml"),
            "manual_pack": str(export_dir / "剪映手动分轨包"),
            "manual_guide": str(export_dir / "剪映手动分轨包" / "分轨摆放说明.tsv"),
        },
        "jianying": draft_install_receipt(draft, install_to_jianying, draft_root),
    }
