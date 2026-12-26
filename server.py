#!/usr/bin/env python3
"""Local HTTP service for the video production console."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from urllib.parse import parse_qs, quote, unquote, urlsplit
import uuid

import auto_cut_pipeline
import caption_clip_pipeline
import cover_pipeline
import cover_webkit
import director_pipeline
import douyin_connectors
import opencli_connector
import repurpose_pipeline
import review_publish
import settings_store
from audio_pipeline import (
    ALIGN, OUTPUTS, STUDIO, VOICE_FORMATS, VOICE_SOURCES, bgm_files, bgm_list, probe_duration,
    rebuild_single_line_audio, render_audio, resolve_bgm, smart_split_script,
)
from visual_pipeline import (
    SCOPES, SKIN_PREVIEWS, STYLES, list_available_skins, positive_duration, read_project,
    render_stills, render_video_with_audio, skin_template, validate_selection,
)


ROOT = Path(__file__).resolve().parent
VAULT_DIR = ROOT.parent / "剧本储备库"
SAMPLES = {}
STATIC = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/styles.css": "styles.css"}
PROJECT_ID = r"[a-f0-9]{32}"
PROJECT_ROUTE = re.compile(
    rf"/api/projects/({PROJECT_ID}|episode-0[56])"
    r"(?:/(upload-voice|build-audio|lock-audio|render-stills|render-video|render-status"
    r"|reviews|revision|revision-status|publish|publish-kit|duplicate|smart-split|quick-preview|cover"
    r"|auto-cut|repurpose(?:/slides)?|subtitles))?")
LINE_ROUTE = re.compile(rf"/api/projects/({PROJECT_ID}|episode-0[56])/lines/(0|[1-9][0-9]{{0,2}})/rebuild-audio")
LINE_IMAGE_ROUTE = re.compile(rf"/api/projects/({PROJECT_ID}|episode-0[56])/lines/(0|[1-9][0-9]{{0,2}})/upload-image")
JOB_ROUTE = re.compile(rf"/api/jobs/({PROJECT_ID})")
PROJECT_MEDIA = re.compile(
    rf"/media/projects/({PROJECT_ID})/audio/(audio_preview\.wav|line_[0-9]+\.wav|"
    r"(?:uploaded_voice|trimmed_[a-f0-9]{32})\.(?:wav|mp3|m4a|mp4|mov))")
WORKSHOP_MEDIA = re.compile(rf"/media/projects/({PROJECT_ID})/(repurpose/slides/slide_[0-9]{{2}}\.png"
                            r"|subtitles/(?:subtitles\.srt|subtitles_styled\.ass)"
                            r"|assets/[A-Za-z0-9._-]+\.(?:png|jpg|jpeg|webp))")
AUDIO_CLIP_FORMATS = {".wav", ".m4a", ".mp3", ".flac", ".aac", ".ogg", ".opus", ".aiff", ".aif"}
VIDEO_CLIP_FORMATS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".mpeg", ".mpg", ".ts"}
SAMPLE_MEDIA = re.compile(r"/media/samples/(episode-0[56])/(video\.mp4|poster\.png)")
LEGACY_STYLES = [
    {"name": name, "description": style["description"], "scenarios": style["scenarios"],
     "preview_url": f"/media/styles/{style['slug']}.jpg"}
    for name, style in STYLES.items() if "slug" in style
]
STYLE_PREVIEWS = {style["preview_url"]: STYLES[style["name"]]["preview"] for style in LEGACY_STYLES}
STYLE_PREVIEW_ROUTE = re.compile(r"/api/styles/([^/]+)/preview")
DIRECTOR_ITEM_ROUTE = re.compile(rf"/api/director/(inspirations|breakdowns)/({PROJECT_ID})")
STUDIO_DRAFT_ROUTE = re.compile(rf"studio/drafts/({PROJECT_ID})")
VAULT_ROUTE = re.compile(rf"vault/({PROJECT_ID})(/import)?")
COVER_MEDIA = re.compile(rf"/media/projects/({PROJECT_ID})/cover/cover_9x16\.png")
STYLE_NAMES = "|".join(re.escape(name) for name in STYLES)
RENDER_MEDIA = re.compile(
    rf"/media/projects/({PROJECT_ID})/((?:render/(?:{STYLE_NAMES})_(?:9x16|16x9)/stills/"
    r"still_静帧_[0-9]+\.[0-9]{2}s\.jpg)|(?:output/(?:preview_15s|v[1-9][0-9]*)\.mp4))")
DELIVERY_MEDIA = re.compile(rf"/media/projects/({PROJECT_ID}|episode-0[56])/((?:publish|revisions)/.+)")
DELIVERY_SUFFIXES = {".jpg", ".png", ".mp4", ".wav", ".srt", ".md", ".txt", ".tsv", ".fcpxml", ".json"}
IDLE_RENDER = {"state": "idle", "scope": None, "progress_pct": 0,
               "stage": "idle", "message": "", "error": None, "job_id": None}
MAX_JSON = 1024 * 1024
MAX_REVIEW_JSON = 32 * 1024 * 1024
MAX_UPLOAD = 256 * 1024 * 1024
MIME = {".jpg": "image/jpeg", ".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
        ".mp4": "video/mp4", ".mov": "video/quicktime", ".js": "text/javascript"}
DRAFT_AUDIO = {"status": "draft", "duration": None, "preview_url": None, "cues": [],
               "alignment": None, "build_id": None, "unmatched_sfx": [], "locked_at": None}
AUDIO_INPUTS = {"lines", "bgm", "voice_source"}
LOBBY_STATUSES = ("draft", "published", "archived", "completed")


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def timestamp(seconds=None):
    moment = datetime.now(timezone.utc) if seconds is None else datetime.fromtimestamp(seconds, timezone.utc)
    return moment.isoformat(timespec="microseconds")


def write_atomic(path, content):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_json(path, value):
    write_atomic(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def normalize_text(value, label, limit, *, required=False):
    if not isinstance(value, str):
        raise ValueError(f"{label}应为文字。")
    if any(ord(char) < 32 and char not in "\t\r\n" for char in value):
        raise ValueError(f"{label}包含不可用字符。")
    value = " ".join(value.split())
    if len(value) > limit or (required and not value):
        raise ValueError(f"{label}须包含 1–{limit} 个字符。" if required else f"{label}最多 {limit} 个字符。")
    return value


def normalize_lines(lines):
    if not isinstance(lines, list) or len(lines) > 160:
        raise ValueError("台词应为数组，最多 160 行。")
    normalized = []
    for number, line in enumerate(lines, 1):
        if isinstance(line, str):
            line = {"text": line}
        if not isinstance(line, dict):
            raise ValueError(f"第 {number} 行应为文字或分镜对象。")
        mode = line.get("mode", "动画")
        if not isinstance(mode, str) or mode not in ALIGN.MODES:
            raise ValueError(f"第 {number} 行镜头模式须为动画、真人或画中画。")
        keywords = line.get("keywords", line.get("emphasis", ""))
        if isinstance(keywords, list) and all(isinstance(word, str) for word in keywords):
            keywords = "、".join(keywords)
        row = {
            "text": normalize_text(line.get("text", ""), f"第 {number} 行台词", 500, required=True),
            "mode": mode,
            "visual": normalize_text(line.get("visual", ""), "画面描述", 500),
            "keywords": normalize_text(keywords, "重点词", 120),
            "sfx_hint": normalize_text(line.get("sfx_hint", line.get("sfx", "")), "音效提示", 160),
        }
        if "speaker" in line:
            row["speaker"] = normalize_text(line["speaker"], "角色", 30, required=True)
        if isinstance(line.get("image"), str) and line["image"].strip():
            img = line["image"].strip()
            if img.startswith("assets/") and ".." not in img and len(img) <= 180:
                row["image"] = img
        normalized.append(row)
    return normalized


def settings(body, settings_path=None):
    updates = {}
    for key, label, limit in (("title", "项目标题", 120), ("aspect", "比例", 16),
                              ("style", "画风", 60), ("mode", "项目模式", 40)):
        if key in body:
            updates[key] = normalize_text(body[key], label, limit, required=True)
    if "lines" in body:
        updates["lines"] = normalize_lines(body["lines"])
    if "bgm" in body:
        updates["bgm"] = resolve_bgm(body["bgm"], settings_path)
    if "voice_source" in body:
        source = body["voice_source"]
        if not isinstance(source, str) or source not in VOICE_SOURCES:
            raise ValueError("请选择有效的声音来源。")
        updates["voice_source"] = source
    return updates


def write_storyboard(directory, lines):
    def table_row(cells):
        return "| " + " | ".join(str(cell).replace("|", r"\|") for cell in cells) + " |"

    rows = ["# 分镜脚本表", "", table_row(ALIGN.SCRIPT_COLUMNS), table_row(["---"] * 6)]
    rows.extend(table_row((index, line["text"], line["mode"], line["visual"],
                           line["keywords"], line["sfx_hint"])) for index, line in enumerate(lines, 1))
    write_atomic(directory / "分镜脚本表.md", "\n".join(rows) + "\n")


def project_media_url(project_id, relative):
    return f"/media/projects/{project_id}/{quote(relative)}"


def vault_files():
    """Use stable, URL-safe IDs. Only files found directly in the vault can be read."""
    if VAULT_DIR.is_symlink() or not VAULT_DIR.is_dir():
        return {}
    return {uuid.uuid5(uuid.NAMESPACE_URL, path.name).hex: path
            for path in sorted(VAULT_DIR.glob("*.json"))
            if not path.name.startswith(".") and not path.is_symlink() and path.is_file()}


def read_vault_script(path):
    try:
        script = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(script, dict) or not isinstance(script.get("title"), str)
                or not isinstance(script.get("topic", ""), str)
                or script.get("mode") not in ("daily", "suibian")
                or not isinstance(script.get("style"), str) or script["style"] not in STYLES
                or not script.get("lines")):
            raise ValueError
        normalize_lines(script["lines"])
    except (ValueError, OSError):
        raise APIError(422, f"无法读取剧本「{path.name}」。") from None
    return script


def vault_summaries():
    summaries = []
    for script_id, path in vault_files().items():
        try:
            script = read_vault_script(path)
        except APIError:
            continue
        lines = script["lines"]
        texts = [line if isinstance(line, str) else line["text"] for line in lines]
        health = script.get("health")
        if not isinstance(health, dict) or not {"est_duration_sec", "score"} <= health.keys():
            health = director_pipeline.check_script_health("\n".join(texts), script["mode"])
        summaries.append({"id": script_id, "filename": path.name, "title": script["title"],
                          "mode": script["mode"], "style": script["style"], "topic": script.get("topic", ""),
                          "line_count": len(lines), "hook": texts[0], "score": health["score"],
                          "est_duration_sec": health["est_duration_sec"]})
    return summaries


def render_selection(project, body):
    selected = {key: body.get(key, project.get(key)) for key in ("style", "aspect")}
    validate_selection(**selected)
    return selected


def lobby_style(project, style):
    if not isinstance(style, str) or style not in STYLES:
        raise ValueError("请选择列表中的画风。")
    aspect = project["aspect"]
    if aspect == "16x9" and not skin_template(style, aspect).is_file():
        aspect = "9x16"
    return {"style": style, "aspect": aspect}


def render_inputs(project, directory):
    if audio_state(project) not in ("audio_ready", "audio_locked"):
        raise APIError(409, "请先生成声音小样。")
    audio = directory / "audio"
    build = project.get("build_id")
    if isinstance(build, str) and re.fullmatch(PROJECT_ID, build):
        audio = audio / "builds" / build
    wav = audio / "audio_preview.wav"
    if any(directory not in path.resolve().parents or not path.is_file()
           for path in (wav, audio / "timeline.js")):
        raise APIError(409, "缺少当前声音小样或时间轴，请重新生成声音。")
    return wav, positive_duration(project.get("duration"))


def bool_field(body, key, default):
    value = body.get(key, default)
    if type(value) is not bool:
        raise ValueError(f"{key} 须为布尔值。")
    return value


def audio_state(project):
    return project.get("audio_status", project["status"])


def update_audio_state(project, updates):
    """Keep an explicitly chosen lobby status when the audio workflow advances."""
    if "audio_status" in project:
        updates = {**updates, "audio_status": updates["status"], "status": project["status"]}
    return {**project, **updates, "updated_at": timestamp()}


def locked_audio(project, directory):
    if audio_state(project) == "audio_locked":
        render_inputs(project, directory)
        return project
    wav, _ = render_inputs(project, directory)
    if not all((wav.parent / name).is_file() for name in ("字幕.srt", "manifest.json")):
        raise APIError(409, "请先生成当前台词的声音小样。")
    return update_audio_state(project, {"status": "audio_locked", "locked_at": timestamp()})


class ProjectStore:
    def __init__(self, state_dir, render_runner=None, revision_dispatcher=None, draft_root=None,
                 settings_path=None):
        self.root = state_dir.resolve()
        self.projects_dir = self.root / "projects"
        self.director_dir = self.root / "data" / "director"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.index = self.root / "data" / "projects.json"
        self.index.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path = Path(settings_path) if settings_path is not None else self.index.with_name("settings.json")
        self.guard = threading.RLock()
        self.project_locks = {}
        self.jobs = {}
        self.render_jobs = {}
        self.render_runner = render_runner
        self.revision_jobs = {}
        self.revision_dispatcher = revision_dispatcher
        self.draft_root = draft_root
        if self.index.exists():
            self.projects = {item["id"]: item for item in json.loads(self.index.read_text(encoding="utf-8"))}
        else:
            self.projects = self.initial_samples()
        # A project document is the source of truth after an interrupted catalog write.
        for path in self.projects_dir.glob("*/project.json"):
            if re.fullmatch(PROJECT_ID, path.parent.name) and not path.parent.is_symlink():
                project = json.loads(path.read_text(encoding="utf-8"))
                if project["id"] == path.parent.name:
                    self.projects[project["id"]] = project
        if not self.index.exists() or self.list() != json.loads(self.index.read_text(encoding="utf-8")):
            write_json(self.index, self.list())

    @staticmethod
    def initial_samples():
        projects = {}
        for project_id, (title, video, poster, style) in SAMPLES.items():
            try:
                duration, updated = probe_duration(video), timestamp(video.stat().st_mtime)
            except (OSError, ValueError, subprocess.SubprocessError):
                duration, updated = None, timestamp()
            projects[project_id] = {
                "id": project_id, "title": title, "status": "completed", "sample": True,
                "aspect": "9x16", "style": style, "mode": "daily", "lines": [], "duration": duration,
                "created_at": updated, "updated_at": updated, "video_path": str(video),
                "video_url": f"/media/samples/{project_id}/video.mp4",
                "poster_url": f"/media/samples/{project_id}/poster.png" if poster.is_file() else None,
            }
        return projects

    def list(self):
        with self.guard:
            return sorted(self.projects.values(), key=lambda project: project["updated_at"], reverse=True)

    def get(self, project_id):
        with self.guard:
            try:
                return self.projects[project_id]
            except KeyError:
                raise APIError(404, "项目不存在。") from None

    def directory(self, project_id):
        return self.projects_dir / project_id

    def save(self, project):
        with self.guard:
            previous = self.projects.get(project["id"], {})
            project = dict(project)
            if any(project.get(key) != previous.get(key) for key in ("title", "lines", "mode", "style")):
                for key in ("publish_kit", "repurpose_pack", "repurpose_slides"):
                    project.pop(key, None)
            if any(project.get(key) != previous.get(key) for key in ("lines", "cues", "build_id")):
                project.pop("subtitles", None)
            write_json(self.directory(project["id"]) / "project.json", project)
            self.update_catalog(project)
        return project

    def update_catalog(self, project):
        with self.guard:
            self.projects[project["id"]] = project
            write_json(self.index, self.list())

    def create(self, body, *, director_source=None):
        updates = settings(body, self.settings_path)
        if "title" not in updates:
            raise ValueError("请填写项目标题。")
        now = timestamp()
        default_style = settings_store.load_settings(self.settings_path)["default_style"]
        project = {**DRAFT_AUDIO, "id": uuid.uuid4().hex, "created_at": now, "updated_at": now,
                   "aspect": "9x16", "style": default_style, "mode": "daily", "lines": [],
                   "bgm": None, "voice_source": "demo_tts", "uploaded_voice": None, **updates}
        if director_source:
            project["director_source"] = director_source
        return self.create_project_directory(project)

    def create_project_directory(self, project, prepare=None):
        directory = self.directory(project["id"])
        directory.mkdir()
        try:
            (directory / "audio").mkdir()
            (directory / "output").mkdir()
            write_storyboard(directory, project["lines"])
            if prepare is not None:
                prepare(directory)
            return self.save(project)
        except Exception:
            if not (directory / "project.json").is_file():
                shutil.rmtree(directory)
            raise

    def duplicate(self, original, directory, body):
        keep_audio = bool_field(body, "keep_audio", False)
        title = normalize_text(body.get("title", f"{original['title'][:115]}（副本）"), "项目标题", 120,
                               required=True)
        selection = lobby_style(original, body.get("style", original["style"]))
        now = timestamp()
        project_id = uuid.uuid4().hex
        config = {key: original[key] for key in ("lines", "mode", "voice_source", "voice_id", "bgm",
                                                  "director_source") if key in original}
        clone = {**DRAFT_AUDIO, **config, **selection, "id": project_id, "title": title,
                 "created_at": now, "updated_at": now, "uploaded_voice": None}
        clone.setdefault("voice_source", "demo_tts")
        clone.setdefault("bgm", None)

        def prepare(target):
            audio = target / "audio"
            uploaded = original.get("uploaded_voice")
            if keep_audio and uploaded:
                source = directory / "audio" / uploaded["file"]
                if (source.parent == directory / "audio" and source.resolve() == source and source.is_file()):
                    shutil.copy2(source, audio / source.name)
                    clone["uploaded_voice"] = {**uploaded, "url": project_media_url(project_id, f"audio/{source.name}")}
            if not keep_audio or audio_state(original) not in ("audio_ready", "audio_locked"):
                return
            wav, _ = render_inputs(original, directory)
            build_id = uuid.uuid4().hex
            take = audio / "builds" / build_id
            take.mkdir(parents=True)
            for source in wav.parent.iterdir():
                if (source.name in OUTPUTS or re.fullmatch(r"line_[0-9]+\.wav", source.name)
                        ) and source.is_file() and source.resolve() == source:
                    shutil.copy2(source, take / source.name)
                    if source.name in OUTPUTS:
                        (audio / source.name).symlink_to(Path("current") / source.name)
            (audio / "current").symlink_to(Path("builds") / build_id, target_is_directory=True)
            if title != original["title"]:
                timeline = take / "timeline.js"
                with timeline.open("a", encoding="utf-8") as stream:
                    stream.write(f"\n;if (window.TL) window.TL.title = {json.dumps(title, ensure_ascii=False)};\n")
            manifest = take / "manifest.json"
            if manifest.is_file():
                data = json.loads(manifest.read_text(encoding="utf-8"))
                write_json(manifest, {**data, "title": title, "voiceover": str(take / "vo_stem.wav"),
                                      "audio_preview": str(take / "audio_preview.wav")})
            clone.update({key: original[key] for key in ("duration", "cues", "alignment", "unmatched_sfx")
                          if key in original})
            clone.update(status="audio_ready", build_id=build_id,
                         preview_url=project_media_url(project_id, "audio/audio_preview.wav") + "?v=" + build_id)

        return self.create_project_directory(clone, prepare)

    @contextmanager
    def edit(self, project_id, *, allow_sample=False):
        with self.guard:
            project = self.get(project_id)
            if not allow_sample and (project.get("sample") or project_id in SAMPLES):
                raise APIError(409, "成片样例为只读。")
            lock = self.project_locks.setdefault(project_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise APIError(409, "该项目正在处理，请稍后重试。")
        try:
            with self.guard:
                project = self.get(project_id)
                if self.render_jobs.get(project_id, {}).get("state") == "running":
                    raise APIError(409, "该项目正在渲染，请稍后重试。")
                if self.revision_jobs.get(project_id, {}).get("state") in review_publish.REVISION_ACTIVE:
                    raise APIError(409, "该项目正在自动返修，请稍后重试。")
                directory = self.directory(project_id)
                if directory.resolve() != directory:
                    raise APIError(404, "项目目录不存在。")
            yield project, directory
        finally:
            lock.release()

    def delete(self, project, directory):
        project_id = project["id"]
        with self.guard, tempfile.TemporaryDirectory(prefix=".delete-", dir=self.projects_dir) as temporary:
            discarded = Path(temporary) / "project"
            if directory.is_dir():
                directory.replace(discarded)
            try:
                write_json(self.index, [item for item in self.list() if item["id"] != project_id])
            except OSError:
                if discarded.exists():
                    discarded.replace(directory)
                raise
            del self.projects[project_id]
            self.render_jobs.pop(project_id, None)
            self.revision_jobs.pop(project_id, None)
            self.project_locks.pop(project_id, None)
            for job_id in [key for key, job in self.jobs.items() if job["project_id"] == project_id]:
                del self.jobs[job_id]

    def revision_status(self, project_id):
        with self.guard:
            project = self.get(project_id)
            versions = self.render_status(project_id)["versions"]
            if project.get("sample") and project.get("video_url"):
                versions = [{"version": "v1", "url": project["video_url"], "style": project["style"],
                             "aspect": project["aspect"], "duration": project.get("duration")}]
            return {**self.revision_jobs.get(project_id, review_publish.REVISION_IDLE),
                    "latest_version": versions[-1]["version"] if versions else None, "versions": versions}

    def start_revision(self, project, directory, order, base, wav, duration):
        project_id = project["id"]
        job_id = uuid.uuid4().hex

        def update(**fields):
            with self.guard:
                self.revision_jobs[project_id].update(fields)

        def work():
            try:
                version = review_publish.run_auto_revision(
                    directory, order["path"], base["style"], base["aspect"], wav, duration,
                    update=update, dispatcher=self.revision_dispatcher, render_runner=self.render_runner)
                with self.guard:
                    self.update_catalog(read_project(directory))
                    update(state="done", progress_pct=100, message=f"{version.stem} 已生成，待复审",
                           result_version=version.stem)
            except Exception as exc:
                update(state="error", message="自动返修失败", error=str(exc)[-2400:] or type(exc).__name__)

        with self.guard:
            self.revision_jobs[project_id] = {
                **review_publish.REVISION_IDLE, "job_id": job_id, "project_id": project_id,
                "state": "dispatching_codex",
                "message": "已提交 Codex 返修", "base_version": base["version"],
            }
            self.jobs[job_id] = self.revision_jobs[project_id]
            try:
                threading.Thread(target=work, name=f"revision-{job_id}").start()
            except RuntimeError:
                self.revision_jobs.pop(project_id, None)
                self.jobs.pop(job_id, None)
                raise
        return job_id

    def render_status(self, project_id):
        with self.guard:
            project = self.get(project_id)
            job = self.render_jobs.get(project_id, IDLE_RENDER)
            current = {key: project.get(key) for key in ("build_id", "style", "aspect")}
            preview = project.get("preview15") or {}
            stills = project.get("render_stills", {}).get(f"{current['style']}_{current['aspect']}") or {}
            versions = [{**entry, "url": project_media_url(project_id, f"output/{entry['filename']}")}
                        for entry in project.get("versions", [])
                        if (self.directory(project_id) / "output" / entry["filename"]).is_file()]
            preview_url = None
            if all(preview.get(key) == value for key, value in current.items()) and preview.get("revision"):
                if (self.directory(project_id) / "output" / "preview_15s.mp4").is_file():
                    preview_url = project_media_url(project_id, "output/preview_15s.mp4") + "?v=" + preview["revision"]
            return {
                **job, "style": current["style"], "aspect": current["aspect"],
                "stills": stills.get("frames", []) if stills.get("build_id") == current["build_id"] else [],
                "preview15_url": preview_url, "preview15_duration": preview.get("duration") if preview_url else None,
                "latest_video_url": versions[-1]["url"] if versions else project.get("video_url"),
                "versions": versions,
            }

    def start_video(self, project, directory, scope, audio_wav, duration, *, no_subtitle=False):
        project_id = project["id"]
        job_id = uuid.uuid4().hex
        style, aspect = project["style"], project["aspect"]

        def update(**fields):
            with self.guard:
                self.render_jobs[project_id].update(fields)

        def progress(percent, stage, message):
            update(progress_pct=percent, stage=stage, message=message)

        def work():
            try:
                render_video_with_audio(directory, style, aspect, scope, audio_wav, duration,
                                        progress_cb=progress, runner=self.render_runner,
                                        no_subtitle=no_subtitle)
                if scope == "preview15":
                    self.save_preview(project, job_id, duration)
                else:
                    self.update_catalog(read_project(directory))
                update(state="done", progress_pct=100, stage="complete",
                       message="黄金开头样片已生成" if scope == "preview15" else "完整成片已生成")
            except Exception as exc:
                update(state="error", stage="error", message="渲染失败",
                       error=str(exc)[-2400:] or type(exc).__name__)

        self.queue_render(project_id, job_id, scope, style, aspect, work)
        return job_id

    def save_preview(self, project, job_id, duration):
        preview = {key: project.get(key) for key in ("style", "aspect", "build_id")}
        preview.update(revision=job_id, duration=min(15, duration))
        return self.save({**project, "preview15": preview, "updated_at": timestamp()})

    def job(self, job_id):
        with self.guard:
            if job_id not in self.jobs:
                raise APIError(404, "任务不存在。")
            return dict(self.jobs[job_id])

    def queue_render(self, project_id, job_id, scope, style, aspect, work):
        with self.guard:
            info = {**IDLE_RENDER, "job_id": job_id, "project_id": project_id, "state": "running", "scope": scope,
                    "stage": "queued", "message": "已提交渲染任务", "job_style": style, "job_aspect": aspect}
            previous = self.render_jobs.get(project_id)
            self.render_jobs[project_id] = self.jobs[job_id] = info
            try:
                threading.Thread(target=work, name=f"render-{job_id}").start()
            except RuntimeError:
                self.jobs.pop(job_id, None)
                if previous is None:
                    self.render_jobs.pop(project_id, None)
                else:
                    self.render_jobs[project_id] = previous
                raise

    def build_project_audio(self, project, directory, updates):
        source = updates.get("voice_source", project["voice_source"])
        bgm = resolve_bgm(updates.get("bgm", project["bgm"]), self.settings_path)
        if not project["lines"]:
            raise APIError(409, "请先保存至少一句台词。")
        voice = project.get("uploaded_voice")
        if source == "uploaded" and (not voice or not (directory / "audio" / voice["file"]).is_file()):
            raise APIError(409, "请先上传口播文件。")
        try:
            result = render_audio(project, directory, source, bgm, voice_id=updates.get("voice_id"),
                                  settings_path=self.settings_path)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            messages = {
                "minimax": "MiniMax 配音失败，请检查本机 API 密钥、服务连通性和音色权限。",
                "uploaded": "口播对轴或混音失败，请核对录音与台词，并检查 FFmpeg。",
                "demo_tts": "本地试听生成失败，请检查 macOS 系统语音和 FFmpeg。",
            }
            raise APIError(422, messages["demo_tts" if source == "free" else source]) from None
        if "voice_id" in updates:
            result["voice_id"] = updates["voice_id"]
        return self.save(update_audio_state(project, {**result, "locked_at": None}))

    def start_quick_preview(self, project, directory, body):
        selected = lobby_style(project, body.get("style", project["style"]))
        validate_selection(**selected)
        changes = settings({key: body[key] for key in ("voice_source", "bgm") if key in body}, self.settings_path)
        needs_audio = bool_field(body, "rebuild_audio", False) or any(
            value != project.get(key) for key, value in changes.items())
        if not needs_audio:
            try:
                render_inputs(project, directory)
            except (APIError, ValueError):
                needs_audio = True

        project_id = project["id"]
        job_id = uuid.uuid4().hex

        def update(**fields):
            with self.guard:
                self.jobs[job_id].update(fields)

        def progress(percent, stage, message):
            update(progress_pct=50 + min(49, max(0, int(percent)) // 2),
                   stage="render", detail_stage=stage, message=message)

        def work():
            current = project
            try:
                if needs_audio:
                    update(stage="audio", progress_pct=25, message="正在生成声音小样")
                    current = self.build_project_audio(current, directory, changes)
                update(stage="lock", progress_pct=40, message="正在锁定声音时间轴")
                locked = locked_audio(current, directory)
                if locked is not current or any(locked.get(key) != value for key, value in selected.items()):
                    current = self.save({**locked, **selected, "updated_at": timestamp()})
                wav, duration = render_inputs(current, directory)
                update(stage="render", progress_pct=50, message="正在渲染样片")
                render_video_with_audio(directory, selected["style"], selected["aspect"], "preview15",
                                        wav, duration, progress_cb=progress, runner=self.render_runner)
                current = self.save_preview(current, job_id, duration)
                preview_url = self.render_status(project_id)["preview15_url"]
                if not preview_url:
                    raise RuntimeError("样片文件不存在。")
                update(state="done", stage="render", progress_pct=100, message="黄金开头样片已生成",
                       result={"project": current, "preview_url": preview_url})
            except Exception as exc:
                message = str(exc) if isinstance(exc, APIError) else "快速样片生成失败，请检查声音小样和渲染环境。"
                update(state="error", error=message, message=message)

        self.queue_render(project_id, job_id, "preview15", selected["style"], selected["aspect"], work)
        return job_id


class Handler(BaseHTTPRequestHandler):
    # A response closes the connection, including after a rejected upload.
    protocol_version = "HTTP/1.0"

    def do_GET(self):
        self.dispatch()

    def do_HEAD(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def do_PUT(self):
        self.dispatch()

    def do_PATCH(self):
        self.dispatch()

    def do_DELETE(self):
        self.dispatch()

    def dispatch(self):
        try:
            host = self.headers.get("Host", "")
            if not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", host, re.I):
                raise APIError(403, "服务仅接受本机请求。")
            origin = self.headers.get("Origin")
            if origin and origin.lower() != f"http://{host.lower()}":
                raise APIError(403, "请从本机工作台发起请求。")
            url = urlsplit(self.path)
            if url.scheme or url.netloc:
                raise APIError(404, "路径不存在。")
            try:
                path = unquote(url.path, errors="strict")
            except UnicodeDecodeError:
                if url.path.startswith("/api/styles/"):
                    raise APIError(404, "画风预览不存在。") from None
                raise
            method = "GET" if self.command == "HEAD" else self.command
            store = self.server.store

            if path == "/api/settings":
                if method == "PATCH":
                    settings_store.update_settings(self.read_json(), store.settings_path)
                if method in ("GET", "PATCH"):
                    config = settings_store.public_settings(store.settings_path)
                    config["available_bgm"] = [{"name": item.stem, "path": str(item)}
                                               for item in bgm_files(store.settings_path)]
                    return self.send_json(200, config)
                raise APIError(405, "请求方法不适用于该接口。")
            if path == "/api/settings/test-connection" and method == "POST":
                body = self.read_json()
                result = settings_store.test_connection(body.get("target"), store.settings_path,
                                                        check_live=bool_field(body, "check_live", False),
                                                        llm_probe=director_pipeline.probe_llm,
                                                        tikhub_probe=douyin_connectors.probe_tikhub)
                return self.send_json(200, result)
            if path.startswith("/api/douyin/"):
                return self.dispatch_douyin(method, path, url.query, store)
            if path.startswith("/api/opencli/"):
                return self.dispatch_opencli(method, path, store)
            if path == "/api/script/smart-split" and method == "POST":
                return self.split_script()
            job = JOB_ROUTE.fullmatch(path)
            if job and method == "GET":
                return self.send_json(200, store.job(job[1]))

            if method == "GET":
                if path in STATIC:
                    return self.serve_file(ROOT / "web" / STATIC[path])
                if path.startswith("/media/"):
                    asset = WORKSHOP_MEDIA.fullmatch(path)
                    if asset:
                        store.get(asset[1])
                        candidate = store.directory(asset[1]) / asset[2]
                        if candidate.resolve() != candidate:
                            raise APIError(404, "文件不存在。")
                        return self.serve_file(candidate, ranged=True, attachment=asset[2].startswith("subtitles/"))
                    return self.serve_file(self.media_path(path, url.query), ranged=True)
                if path == "/api/health":
                    return self.send_json(200, {"ok": True, "version": "v1-phase1"})
                if path == "/api/bgm-list":
                    return self.send_json(200, bgm_list(store.settings_path))
                if path == "/api/cover/layouts":
                    return self.send_json(200, {"layouts": cover_pipeline.list_cover_layouts()})
                if path == "/api/styles":
                    if parse_qs(url.query).get("format") == ["legacy"]:
                        return self.send_json(200, LEGACY_STYLES)
                    return self.send_json(200, {"styles": list_available_skins()})
                preview = STYLE_PREVIEW_ROUTE.fullmatch(path)
                if preview and preview[1] in STYLES:
                    candidate = SKIN_PREVIEWS / f"{preview[1]}.jpg"
                    if candidate.resolve() == candidate:
                        return self.serve_file(candidate, ranged=True)
                if path == "/api/projects":
                    return self.send_json(200, store.list())
            if path.startswith("/api/director/"):
                return self.dispatch_director(method, path, url.query, store.director_dir)
            if path == "/api/projects" and method == "POST":
                return self.send_json(201, store.create(self.read_json()))

            line_route = LINE_ROUTE.fullmatch(path)
            if line_route and method == "POST":
                with store.edit(line_route[1]) as (project, directory):
                    return self.rebuild_line(project, directory, int(line_route[2]))
            line_img_route = LINE_IMAGE_ROUTE.fullmatch(path)
            if line_img_route and method == "POST":
                with store.edit(line_img_route[1]) as (project, directory):
                    return self.upload_line_image(project, directory, int(line_img_route[2]))

            route = PROJECT_ROUTE.fullmatch(path)
            if route:
                project_id, action = route.groups()
                if method == "GET" and action is None:
                    return self.send_json(200, store.get(project_id))
                if method == "GET" and action == "render-status":
                    return self.send_json(200, store.render_status(project_id))
                if method == "GET" and action == "revision-status":
                    return self.send_json(200, store.revision_status(project_id))
                if method == "GET" and action == "reviews":
                    store.get(project_id)
                    return self.send_json(200, {"notes": review_publish.load_reviews(store.directory(project_id))})
                if method == "PUT" and action == "reviews":
                    body = self.read_json(MAX_REVIEW_JSON)
                    with store.edit(project_id, allow_sample=True) as (_, directory):
                        return self.send_json(200, {"notes": review_publish.save_reviews(directory, body.get("notes"))})
                if method == "POST" and action in {"revision", "publish"}:
                    body = self.read_json()
                    with store.edit(project_id, allow_sample=True) as (project, directory):
                        if action == "revision":
                            return self.make_revision(project, directory, body)
                        return self.publish_project(project, directory, body)
                if method == "DELETE" and action is None:
                    project = store.get(project_id)
                    if project.get("sample") or project_id in SAMPLES:
                        batch_api = parse_qs(url.query).get("api_version") == ["2"]
                        raise APIError(400 if batch_api else 409, "成片样例为只读。")
                    with store.edit(project_id) as (project, directory):
                        store.delete(project, directory)
                        return self.send_json(200, {"ok": True, "id": project_id})
                if method in ("PUT", "PATCH") and action is None:
                    with store.edit(project_id) as (project, directory):
                        return self.update_project(project, directory, lobby=method == "PATCH")
                if method == "POST" and action == "smart-split":
                    store.get(project_id)
                    return self.split_script()
                if method == "POST" and action in {
                    "lock-audio", "upload-voice", "build-audio", "render-stills", "render-video",
                    "duplicate", "quick-preview", "cover", "publish-kit", "auto-cut",
                    "repurpose", "repurpose/slides", "subtitles"
                }:
                    with store.edit(project_id, allow_sample=action == "duplicate") as (project, directory):
                        if action in ("repurpose", "repurpose/slides", "subtitles"):
                            return self.publish_assets(project, directory, action)
                        if action == "publish-kit":
                            body = self.read_json()
                            updated = dict(project)
                            kit = director_pipeline.generate_publish_kit(
                                updated, engine=body.get("engine"), settings_path=store.settings_path)
                            updated = store.save({**updated, "publish_kit": kit, "updated_at": timestamp()})
                            return self.send_json(200, {"project": updated, "publish_kit": kit})
                        if action == "cover":
                            return self.make_cover(project, directory)
                        if action == "duplicate":
                            return self.send_json(201, store.duplicate(project, directory, self.read_json()))
                        if action == "quick-preview":
                            job_id = store.start_quick_preview(project, directory, self.read_json())
                            return self.send_json(202, {"job_id": job_id, "state": "running", "scope": "preview15"})
                        if action == "render-stills":
                            return self.make_stills(project, directory)
                        if action == "render-video":
                            return self.start_video(project, directory)
                        if action == "lock-audio":
                            self.read_json()
                            return self.lock_audio(project, directory)
                        if audio_state(project) == "audio_locked":
                            raise APIError(409, "声音时间轴已锁定。")
                        if action == "auto-cut":
                            self.read_json()
                            updated = self.trim_voice(project, directory)
                            return self.send_json(200, {"project": updated, "report": updated["auto_cut_report"]})
                        if action == "upload-voice":
                            return self.upload_voice(project, directory, parse_qs(url.query).get("auto_cut") == ["1"])
                        return self.build_audio(project, directory)
                raise APIError(405, "请求方法不适用于该接口。")
            raise APIError(404, "路径不存在。")
        except APIError as exc:
            self.send_json(exc.status, {"ok": False, "error": str(exc)})
        except ValueError as exc:
            self.send_json(400, {"ok": False, "error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self.log_error("request failed: %s", type(exc).__name__)
            self.send_json(500, {"ok": False, "error": "本机处理失败，请检查素材和服务日志。"})

    def dispatch_douyin(self, method, path, query, store):
        route = path.removeprefix("/api/douyin/")
        if (method, route) == ("GET", "official/status"):
            return self.send_json(200, douyin_connectors.get_douyin_cli_status(settings_path=store.settings_path))
        if (method, route) == ("POST", "official/login/begin"):
            body = self.read_json()
            result = douyin_connectors.begin_douyin_qr_login(
                settings_path=store.settings_path, force=bool_field(body, "force", False))
            qr_path = result.pop("qr_image_path", "")
            with store.guard:
                store.douyin_qr_path = qr_path
            result["has_qr_image"] = bool(qr_path)
            result["qr_url"] = f"/api/douyin/official/qr?t={uuid.uuid4().hex[:10]}" if qr_path else ""
            return self.send_json(200, result)
        if (method, route) == ("GET", "official/qr"):
            with store.guard:
                qr_path = getattr(store, "douyin_qr_path", "")
            candidate = Path(qr_path) if qr_path else None
            if not candidate or not candidate.is_file() or candidate.suffix.lower() != ".png":
                raise APIError(404, "当前没有可用的抖音登录二维码，请重新发起扫码登录。")
            return self.serve_file(candidate, ranged=False)
        if (method, route) == ("POST", "official/login/complete"):
            self.read_json()
            result = douyin_connectors.complete_douyin_qr_login(settings_path=store.settings_path)
            if result.get("status") == "authorized":
                with store.guard:
                    store.douyin_qr_path = ""
            return self.send_json(200, result)
        if (method, route) == ("GET", "official/videos"):
            refresh = parse_qs(query).get("refresh") == ["1"]
            return self.send_json(200, douyin_connectors.list_official_videos(
                data_dir=store.director_dir, settings_path=store.settings_path, refresh=refresh))
        if (method, route) == ("POST", "tikhub/analyze"):
            body = self.read_json()
            share_url = body.get("share_url") or body.get("text") or ""
            if not isinstance(share_url, str) or not share_url.strip():
                raise ValueError("请粘贴抖音分享口令或视频链接。")
            result = douyin_connectors.analyze_douyin_share_url(
                share_url, data_dir=store.director_dir, settings_path=store.settings_path,
                save=bool_field(body, "save", True))
            return self.send_json(200, result)
        if (method, route) == ("GET", "tikhub/hot-search"):
            rows = douyin_connectors.fetch_tikhub_douyin_hot_search(settings_path=store.settings_path)
            items = [{"title": t, "url": u, "summary": s} for t, u, s in rows]
            return self.send_json(200, {"items": items})
        raise APIError(404, "抖音接口不存在。")

    def dispatch_opencli(self, method, path, store):
        try:
            return self._dispatch_opencli_inner(method, path, store)
        except RuntimeError as exc:
            self.log_error("opencli error: %s", exc)
            raise APIError(502, str(exc))

    def _dispatch_opencli_inner(self, method, path, store):
        route = path.removeprefix("/api/opencli/")
        if (method, route) == ("GET", "status"):
            return self.send_json(200, opencli_connector.opencli_status())
        if (method, route) == ("POST", "update"):
            body = self.read_json()
            execute = bool_field(body, "execute", False)
            return self.send_json(200, opencli_connector.opencli_check_update(execute_upgrade=execute))
        if (method, route) == ("POST", "search"):
            body = self.read_json()
            platform = body.get("platform", "")
            query = body.get("query", "")
            limit = body.get("limit", 12)
            return self.send_json(200, opencli_connector.opencli_search(platform, query, limit=limit))
        if (method, route) == ("POST", "publish/douyin"):
            body = self.read_json()
            project_id = (body.get("project_id") or "").strip()
            if not project_id:
                raise ValueError("缺少项目 ID，请先打开一个已渲染成片的项目。")
            project = store.get(project_id)
            directory = store.directory(project_id).resolve()
            versions = project.get("versions") or []
            req_ver = (body.get("version") or "").strip()
            chosen = None
            if req_ver:
                for item in versions:
                    if item.get("version") == req_ver or item.get("file") == req_ver:
                        chosen = item
                        break
            if chosen is None and versions:
                chosen = versions[-1]
            video_candidate = None
            if chosen and chosen.get("file"):
                video_candidate = (directory / "output" / Path(chosen["file"]).name).resolve()
            elif project.get("video_file"):
                video_candidate = (directory / "output" / Path(project["video_file"]).name).resolve()
            else:
                out_dir = directory / "output"
                mp4s = sorted(out_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime) if out_dir.is_dir() else []
                if mp4s:
                    video_candidate = mp4s[-1].resolve()
            if not video_candidate or not video_candidate.is_file():
                raise ValueError("当前项目还没有可用的成片 MP4，请先完成渲染。")
            try:
                video_candidate.relative_to(directory)
            except ValueError:
                raise APIError(403, "成片路径超出项目目录范围。")
            cover_candidate = ""
            if bool_field(body, "use_cover", True):
                for rel in ("cover/cover_3x4.jpg", "cover/cover_9x16.png"):
                    cand = (directory / rel).resolve()
                    if cand.is_file():
                        cover_candidate = str(cand)
                        break
            title = (body.get("title") or project.get("title") or "").strip()
            caption = (body.get("caption") or "").strip()
            mode = (body.get("mode") or "schedule").strip()
            schedule_at = (body.get("schedule_at") or "").strip()
            visibility = (body.get("visibility") or "public").strip()
            result = opencli_connector.opencli_publish_douyin(
                video_candidate,
                title=title,
                caption=caption,
                cover_path=cover_candidate,
                mode=mode,
                schedule_at=schedule_at,
                visibility=visibility,
            )
            return self.send_json(200, result)
        if (method, route) == ("POST", "publish/xiaohongshu"):
            body = self.read_json()
            project_id = (body.get("project_id") or "").strip()
            if not project_id:
                raise ValueError("缺少项目 ID，请先打开一个项目。")
            project = store.get(project_id)
            directory = store.directory(project_id).resolve()
            images = []
            cover_3x4 = (directory / "cover" / "cover_3x4.jpg").resolve()
            if cover_3x4.is_file():
                images.append(str(cover_3x4))
            slides_dir = directory / "repurpose" / "slides"
            if slides_dir.is_dir():
                for slide in sorted(slides_dir.glob("*.png")):
                    resolved = slide.resolve()
                    if resolved.is_file() and str(resolved) not in images:
                        images.append(str(resolved))
            if not images:
                cover_9x16 = (directory / "cover" / "cover_9x16.png").resolve()
                if cover_9x16.is_file():
                    images.append(str(cover_9x16))
            raw_topics = body.get("topics") or []
            if isinstance(raw_topics, str):
                topics = [t.strip() for t in re.split(r"[,，、\s]+", raw_topics) if t.strip()]
            elif isinstance(raw_topics, list):
                topics = [str(t).strip() for t in raw_topics if str(t).strip()]
            else:
                topics = []
            result = opencli_connector.opencli_publish_xiaohongshu(
                body.get("content") or "",
                title=body.get("title") or project.get("title") or "",
                image_paths=images,
                topics=topics,
                draft=bool_field(body, "draft", False),
            )
            return self.send_json(200, result)
        raise APIError(404, "OpenCLI 接口不存在。")

    def dispatch_director(self, method, path, query, directory):
        route = path.removeprefix("/api/director/")
        director = director_pipeline
        settings_path = self.server.store.settings_path
        if method == "POST" and route in ("clips/suggest", "clips/extract"):
            return self.director_clips(directory, route, self.read_json())
        if route == "vault" and method == "GET":
            return self.send_json(200, {"scripts": vault_summaries()})
        vault_route = VAULT_ROUTE.fullmatch(route)
        if vault_route:
            path_in_vault = vault_files().get(vault_route[1])
            if path_in_vault is None:
                raise APIError(404, "储备库剧本不存在。")
            if method == "GET" and not vault_route[2]:
                return self.send_json(200, {"script": read_vault_script(path_in_vault)})
            if method == "POST" and vault_route[2]:
                self.read_json()
                return self.push_studio_project(read_vault_script(path_in_vault), directory, vault_id=vault_route[1])
        if (method, route) == ("GET", "trends"):
            return self.send_json(200, director.get_cached_trends(directory, settings_path=settings_path))
        if (method, route) == ("POST", "trends/refresh"):
            keywords = self.read_json().get("keywords")
            if keywords is not None and not isinstance(keywords, list):
                raise ValueError("关注词须为字符串列表。")
            return self.send_json(200, director.fetch_trends(keywords, data_dir=directory, settings_path=settings_path))
        if route == "inspirations":
            if method == "GET":
                tag = parse_qs(query).get("tag", [None])[0]
                return self.send_json(200, director.list_inspirations(directory, tag=tag))
            if method == "POST":
                body = self.read_json()
                item = director.add_inspiration(body.get("text"), tag=body.get("tag"),
                                                source=body.get("source", "manual"), title=body.get("title"),
                                                data_dir=directory)
                return self.send_json(200, item)
        if (method, route) == ("GET", "breakdowns"):
            return self.send_json(200, director.list_breakdowns(directory))
        if (method, route) == ("POST", "breakdowns/analyze"):
            body = self.read_json()
            fields = {key: body.get(key, "") for key in ("text", "title", "source_url", "media_path")}
            if any(not isinstance(value, str) or "\x00" in value for value in fields.values()):
                raise ValueError("文案、标题、来源链接和本地路径须为文字。")
            fields["media_path"] = fields["media_path"].strip()
            if not fields["text"].strip() and not fields["media_path"]:
                raise ValueError("请粘贴文案或填写本地媒体路径。")
            result = director.analyze_viral_content(**fields, data_dir=directory, save=bool_field(body, "save", True))
            return self.send_json(200, result)
        if (method, route) == ("POST", "health-check"):
            body = self.read_json()
            if "lines" in body:
                lines = normalize_lines(body["lines"])
                mode = body.get("mode", "daily")
                result = director.check_script_health("\n".join(line["text"] for line in lines), mode)
                result["cleaned_lines"] = [
                    director.check_script_health(line["text"], mode)["auto_cleaned_text"] for line in lines
                ]
                return self.send_json(200, result)
            return self.send_json(200, director.check_script_health(body.get("text"), body.get("mode", "daily")))
        if (method, route) == ("GET", "studio/modes"):
            return self.send_json(200, {"modes": director.WRITING_MODES})
        if method == "POST" and route in {"studio/hooks", "studio/expand", "studio/rewrite-line"}:
            body = self.read_json()
            if route == "studio/rewrite-line":
                return self.send_json(200, director.rewrite_line(
                    body.get("line_text", body.get("text")), topic=body.get("topic", ""),
                    mode=body.get("mode", "graduate_rant"), engine=body.get("engine"), settings_path=settings_path))
            options = {"topic": body.get("topic"), "mode": body.get("mode", "graduate_rant"),
                       "skeleton": body.get("skeleton", ""), "engine": body.get("engine"),
                       "settings_path": settings_path}
            if route == "studio/hooks":
                return self.send_json(200, director.generate_hooks(**options))
            result = director.expand_script(**options, selected_hook=body.get("selected_hook"),
                                            selected_title=body.get("selected_title", ""),
                                            data_dir=directory, save_draft=bool_field(body, "save_draft", True))
            return self.send_json(200, result)
        if (method, route) == ("GET", "studio/drafts"):
            return self.send_json(200, director.list_drafts(directory))
        draft_route = STUDIO_DRAFT_ROUTE.fullmatch(route)
        if method == "DELETE" and draft_route:
            if director.delete_draft(draft_route[1], directory):
                return self.send_json(200, {"ok": True, "id": draft_route[1]})
            raise APIError(404, "脚本草稿不存在。")
        if (method, route) == ("POST", "studio/push-to-production"):
            return self.push_studio_project(self.read_json(), directory)

        item_route = DIRECTOR_ITEM_ROUTE.fullmatch(path)
        if item_route:
            collection, item_id = item_route.groups()
            if method == "PATCH" and collection == "inspirations":
                item = director.update_inspiration(item_id, self.read_json(), directory)
                if item is not None:
                    return self.send_json(200, item)
                raise APIError(404, "灵感不存在。")
            if method == "DELETE":
                delete = director.delete_inspiration if collection == "inspirations" else director.delete_breakdown
                if delete(item_id, directory):
                    return self.send_json(200, {"ok": True, "id": item_id})
                raise APIError(404, "记录不存在。")
        if route in {"trends", "trends/refresh", "inspirations", "breakdowns",
                     "breakdowns/analyze", "health-check", "studio/hooks", "studio/expand", "studio/modes",
                     "studio/drafts", "studio/push-to-production", "studio/rewrite-line", "vault"
                     } or item_route or draft_route or vault_route:
            raise APIError(405, "请求方法不适用于该接口。")
        raise APIError(404, "路径不存在。")

    def push_studio_project(self, body, directory, *, vault_id=None):
        lines = body.get("lines")
        if not isinstance(lines, list) or not 1 <= len(lines) <= 160:
            raise ValueError("请填写 1–160 行台词。")
        lines = [{**line, "keywords": line.get("keywords", line.get("emphasis", "")),
                  "sfx_hint": line.get("sfx_hint", line.get("sfx", ""))}
                 if isinstance(line, dict) else line for line in lines]
        draft_id = body.get("draft_id")
        if draft_id is not None and (not isinstance(draft_id, str) or not re.fullmatch(PROJECT_ID, draft_id)):
            raise ValueError("草稿编号无效。")
        saved = next((item for item in director_pipeline.list_drafts(directory)
                      if item["id"] == draft_id), {}) if draft_id else {}
        topic = normalize_text(body.get("topic", saved.get("topic", "")), "选题", 500)
        mode = body.get("mode", saved.get("project_mode", "daily"))
        if mode not in ("daily", "suibian"):
            raise ValueError("项目模式须为 daily 或 suibian。")
        persona = saved.get("mode") or ("xiaod_drama" if mode == "suibian" else "graduate_rant")
        style = body.get("style", director_pipeline.WRITING_MODES[persona]["recommended_skin"])
        if not isinstance(style, str) or style not in STYLES or not skin_template(style, "9x16").is_file():
            raise ValueError("请选择支持 9:16 的画风。")
        source = {key: value for key, value in {"topic": topic, "draft_id": draft_id}.items() if value}
        if vault_id:
            # Retain the authored lines alongside the production storyboard's editable field format.
            source.update(vault_id=vault_id, lines=body["lines"])
        project = self.server.store.create({"title": body.get("title", saved.get("title")),
                                            "style": style, "mode": mode, "lines": lines},
                                           director_source=source)
        return self.send_json(201, {"project": project, "project_id": project["id"]})

    def send_json(self, status, value):
        data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def body_length(self, limit):
        if self.headers.get("Transfer-Encoding"):
            raise APIError(411, "请求需要固定 Content-Length。")
        value = self.headers.get("Content-Length", "0")
        if not re.fullmatch(r"[0-9]{1,12}", value):
            raise APIError(400, "Content-Length 无效。")
        size = int(value)
        if size > limit:
            raise APIError(413, f"请求大小超过 {limit // 1024 // 1024} MB。")
        return size

    def read_json(self, limit=MAX_JSON):
        size = self.body_length(limit)
        if size == 0:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise APIError(415, "请发送 application/json。")
        try:
            data = json.loads(self.rfile.read(size))
        except (ValueError, UnicodeError):
            raise APIError(400, "JSON 格式无效。") from None
        if not isinstance(data, dict):
            raise APIError(400, "请发送 JSON 对象。")
        return data

    def upload_line_image(self, project, directory, line_index):
        lines = list(project.get("lines") or [])
        if not 0 <= line_index < len(lines):
            raise ValueError("台词行号超出范围。")
        raw = self.read_body(15 * 1024 * 1024)
        if not raw:
            raise ValueError("上传图片为空。")
        ctype = (self.headers.get("Content-Type") or "").lower()
        if raw.startswith(b"\x89PNG\r\n\x1a\n") or "png" in ctype:
            ext = ".png"
        elif raw.startswith(b"\xff\xd8\xff") or "jpeg" in ctype or "jpg" in ctype:
            ext = ".jpg"
        elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP" or "webp" in ctype:
            ext = ".webp"
        else:
            raise ValueError("仅支持 PNG、JPG 或 WEBP 图片。")
        assets_dir = directory / "assets"
        assets_dir.mkdir(exist_ok=True)
        name = f"line_{line_index + 1:02d}_{uuid.uuid4().hex[:8]}{ext}"
        (assets_dir / name).write_bytes(raw)
        rel = f"assets/{name}"
        lines[line_index] = {**lines[line_index], "image": rel}
        updated = self.server.store.save({**project, "lines": lines, "updated_at": timestamp()})
        return self.send_json(200, {
            "image": rel,
            "image_url": project_media_url(project["id"], rel),
            "project": updated,
        })

    def split_script(self):
        body = self.read_json()
        result = smart_split_script(body.get("text"), body.get("max_chars", 18))
        return self.send_json(200, result)

    def update_project(self, project, directory, *, lobby=False):
        body = self.read_json()
        if lobby:
            options = {key: body[key] for key in ("title", "style", "mode") if key in body}
            updates = settings(options, self.server.store.settings_path)
            if "style" in updates:
                updates.update(lobby_style(project, updates["style"]))
            if "mode" in updates and updates["mode"] not in ("daily", "suibian"):
                raise ValueError("项目模式须为 daily 或 suibian。")
            if "status" in body:
                if body["status"] not in LOBBY_STATUSES:
                    raise ValueError("请选择有效的项目状态。")
                updates.update(status=body["status"], audio_status=audio_state(project))
            return self.send_json(200, self.save_render_selection(project, updates))
        updates = settings(body, self.server.store.settings_path)
        changes = {key: value for key, value in updates.items() if value != project.get(key)}
        if not changes:
            return self.send_json(200, project)
        rebuild = bool(AUDIO_INPUTS.intersection(changes))
        if rebuild and audio_state(project) == "audio_locked":
            raise APIError(409, "声音时间轴已锁定。")
        if "lines" in changes:
            write_storyboard(directory, changes["lines"])
        updated = update_audio_state(project, {**DRAFT_AUDIO, **changes}) if rebuild else {
            **project, **changes, "updated_at": timestamp()}
        updated = self.server.store.save(updated)
        return self.send_json(200, updated)

    def publish_assets(self, project, directory, action):
        body = self.read_json()
        store = self.server.store
        media = f"/media/projects/{project['id']}"
        if action == "repurpose":
            pack = repurpose_pipeline.build_repurpose_pack(
                {**project, "project_dir": str(directory)}, engine=body.get("engine"),
                settings_path=store.settings_path)
            changes = {"repurpose_pack": pack, "repurpose_slides": []}
            result = {"pack": pack}
        elif action == "repurpose/slides":
            pack = project.get("repurpose_pack")
            if not pack:
                raise APIError(409, "请先生成多平台成品。")
            style = body.get("style", project["style"])
            if not isinstance(style, str) or style not in cover_pipeline.SKINS:
                raise ValueError("请选择有效的卡片画风。")
            paths = repurpose_pipeline.render_xhs_slides(
                directory, pack["xiaohongshu"]["slides"], style=style,
                renderer=store.render_runner or cover_webkit.render_still)
            cards = [{"index": index, "filename": Path(path).name,
                      "url": f"{media}/repurpose/slides/{Path(path).name}"}
                     for index, path in enumerate(paths, 1)]
            changes = {"repurpose_slides": cards}
            result = {"slides": cards}
        else:
            style = body.get("style_preset", "viral_gold")
            if style not in ("viral_gold", "apple_clean", "cinema_sub"):
                raise ValueError("请选择有效的字幕风格。")
            folder = directory / "subtitles"
            if folder.resolve() != folder or any((folder / name).is_symlink()
                                                  for name in ("subtitles.srt", "subtitles_styled.ass")):
                raise ValueError("字幕路径无效。")
            if not project.get("lines") and not project.get("cues") and not project.get("alignment"):
                raise ValueError("请先添加台词再导出字幕。")
            result = caption_clip_pipeline.export_project_subtitles(project, directory, style_preset=style)
            result.update(style_preset=style, srt_url=f"{media}/subtitles/subtitles.srt",
                          ass_url=f"{media}/subtitles/subtitles_styled.ass")
            changes = {"subtitles": result}
        updated = store.save({**project, **changes, "updated_at": timestamp()})
        return self.send_json(200, {**result, "project": updated})

    def director_clips(self, directory, route, body):
        value = body.get("media_path")
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError("请填写本地素材路径。")
        source = Path(value.strip()).expanduser()
        suffix = source.suffix.lower()
        if not source.is_absolute() or ".." in source.parts or suffix not in AUDIO_CLIP_FORMATS | VIDEO_CLIP_FORMATS:
            raise ValueError("请填写音视频文件的本地绝对路径。")
        if not source.is_file():
            raise APIError(404, "找不到本地素材。")

        def seconds(key, default=None):
            number = body.get(key, default)
            if type(number) not in (int, float) or abs(number) > 1e15 or not math.isfinite(number):
                raise ValueError(f"{key} 须为有效秒数。")
            return float(number)

        if route == "clips/suggest":
            result = caption_clip_pipeline.suggest_highlight_clips(
                source, target_min_sec=seconds("target_min_sec", 30), target_max_sec=seconds("target_max_sec", 50))
        else:
            start, end = seconds("start_sec"), seconds("end_sec")
            label = normalize_text(body.get("label", "高光片段"), "片段名称", 120, required=True)
            folder = directory / "clips"
            if folder.resolve() != folder:
                raise ValueError("切片输出目录无效。")
            stem = re.sub(r"[^\w-]+", "-", label).strip("-")[:40] or "clip"
            filename = f"{stem}-{uuid.uuid4().hex}" + (".wav" if suffix in AUDIO_CLIP_FORMATS else ".mp4")
            path = caption_clip_pipeline.extract_clip(source, start, end, folder / filename)
            result = dict(output_path=str(path), label=label, start_sec=start, end_sec=end,
                          duration_sec=end-start, media_path=str(source))
        return self.send_json(200, result)

    def cut_recording(self, project, audio, source, recording):
        file = f"trimmed_{uuid.uuid4().hex}{Path(recording['file']).suffix}"
        try:
            report = auto_cut_pipeline.auto_trim_media(source, audio / file)
        except RuntimeError as exc:
            raise APIError(422, "精剪失败，请检查素材音轨。") from exc
        trimmed = {**recording, "file": file, "duration": report["trimmed_duration"],
                   "url": project_media_url(project["id"], f"audio/{file}")}
        return {"auto_cut_report": report, "uploaded_voice": trimmed}

    def trim_voice(self, project, directory):
        audio = directory / "audio"
        if audio.resolve() != audio:
            raise ValueError("口播目录无效。")
        recording = project.get("uploaded_voice")
        if recording:
            source = audio / recording["file"]
            if source.parent != audio or source.resolve() != source or not source.is_file():
                raise APIError(409, "找不到已上传的口播。")
            previous = project.get("auto_cut_report")
            if previous and previous.get("output_path") == str(source):
                if project.get("voice_source") == "uploaded":
                    return project
                return self.server.store.save(update_audio_state(project, {**DRAFT_AUDIO, "voice_source": "uploaded"}))
        else:
            source = (audio / "audio_preview.wav").resolve()
            if audio not in source.parents or not source.is_file():
                raise APIError(409, "请先上传真人口播或生成声音小样。")
            recording = {"name": "声音小样", "file": "audio_preview.wav"}
        cut = self.cut_recording(project, audio, source, recording)
        updated = update_audio_state(project, {**DRAFT_AUDIO, **cut, "voice_source": "uploaded"})
        return self.server.store.save(updated)

    def upload_voice(self, project, directory, auto_cut=False):
        size = self.body_length(MAX_UPLOAD)
        if size == 0:
            raise APIError(400, "请上传一份口播文件。")
        if (directory / "audio").resolve() != directory / "audio":
            raise ValueError("口播目录无效。")
        with tempfile.TemporaryDirectory(prefix=".voice-upload-", dir=directory / "audio") as temporary:
            staging = Path(temporary) / "upload"
            if self.headers.get_content_type() == "multipart/form-data":
                header = self.headers["Content-Type"].encode("utf-8")
                message = BytesParser(policy=policy.default).parsebytes(
                    b"Content-Type: " + header + b"\r\nMIME-Version: 1.0\r\n\r\n" + self.rfile.read(size))
                if not message.is_multipart() or message.defects:
                    raise APIError(400, "multipart 表单格式无效。")
                files = [part for part in message.iter_parts()
                         if part.get_content_disposition() == "form-data" and part.get_filename()]
                auto_cut = auto_cut or any(part.get_param("name", header="content-disposition") == "auto_cut"
                                           and part.get_payload(decode=True) == b"1"
                                           for part in message.iter_parts() if not part.get_filename())
                if len(files) != 1:
                    raise APIError(400, "请一次上传一份口播文件。")
                filename = files[0].get_filename()
                staging.write_bytes(files[0].get_payload(decode=True))
            else:
                filename = unquote(self.headers.get("X-Filename", ""))
                with staging.open("wb") as stream:
                    remaining = size
                    while remaining:
                        chunk = self.rfile.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise APIError(400, "上传中断，请重试。")
                        stream.write(chunk)
                        remaining -= len(chunk)
            filename = Path(filename.replace("\\", "/")).name
            extension = Path(filename).suffix.lower()
            if extension not in VOICE_FORMATS:
                raise APIError(415, "口播支持 WAV、MP3、M4A、MP4 和 MOV。")
            try:
                duration = probe_duration(staging, audio_only=True, input_format=VOICE_FORMATS[extension])
            except (ValueError, subprocess.SubprocessError):
                raise APIError(422, "无法读取口播音轨，请检查上传文件。") from None
            file = f"uploaded_voice{extension}"
            target = directory / "audio" / file
            previous = project.get("uploaded_voice")
            recording = {"file": file, "name": filename, "duration": duration,
                         "url": f"/media/projects/{project['id']}/audio/{file}"}
            changes = self.cut_recording(project, target.parent, staging, recording) if auto_cut else {
                "uploaded_voice": recording, "auto_cut_report": None}
            staging.replace(target)
            updated = self.server.store.save(update_audio_state(
                project, {**DRAFT_AUDIO, **changes, "voice_source": "uploaded"}))
            if previous and previous["file"] != file:
                obsolete = target.parent / previous["file"]
                if obsolete.parent == target.parent and obsolete.resolve() == obsolete:
                    obsolete.unlink(missing_ok=True)
                    if obsolete.name.startswith("trimmed_"):
                        obsolete.with_name(obsolete.name + ".report.json").unlink(missing_ok=True)
        return self.send_json(201, updated)

    def build_audio(self, project, directory):
        body = self.read_json()
        store = self.server.store
        updates = settings({key: body[key] for key in ("bgm", "voice_source") if key in body}, store.settings_path)
        if "voice_id" in body:
            updates["voice_id"] = normalize_text(body["voice_id"], "音色 ID", 160)
        return self.send_json(200, store.build_project_audio(project, directory, updates))

    def rebuild_line(self, project, directory, index):
        body = self.read_json()
        if index >= len(project["lines"]):
            raise APIError(404, "台词行不存在。")
        render_inputs(project, directory)
        text = normalize_text(body["text"], "台词", 500, required=True) if "text" in body else None
        source = body.get("voice_source")
        if "voice_source" in body and source not in ("free", "minimax", "demo_tts"):
            raise ValueError("局部重配仅支持本地试听和 MiniMax。")
        voice_id = normalize_text(body["voice_id"], "音色 ID", 160) if "voice_id" in body else None
        store = self.server.store
        try:
            result = rebuild_single_line_audio(project, directory, index, text=text, voice_source=source,
                                               voice_id=voice_id, settings_path=store.settings_path)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            raise APIError(422, "单句重配失败，请检查音色设置、原声音频和 FFmpeg。") from None
        line_url = result.pop("line_audio_url")
        if result["lines"] != project["lines"]:
            write_storyboard(directory, result["lines"])
        updated = store.save(update_audio_state(project, {**result, "locked_at": None}))
        return self.send_json(200, {"project": updated, "line_audio_url": line_url})

    def lock_audio(self, project, directory):
        locked = locked_audio(project, directory)
        return self.send_json(200, project if locked is project else self.server.store.save(locked))

    def save_render_selection(self, project, selection):
        if any(project.get(key) != value for key, value in selection.items()):
            return self.server.store.save({**project, **selection, "updated_at": timestamp()})
        return project

    def make_cover(self, project, directory):
        body = self.read_json()
        title = normalize_text(body.get("title", project["title"]), "封面主标题", 120, required=True)
        subtitle = normalize_text(body.get("subtitle", ""), "封面副标题", 220)
        badge = normalize_text(body.get("badge", ""), "顶部角标", 80)
        style = body.get("style", project["style"])
        layout = body.get("layout", "impact_poster")
        if not isinstance(style, str) or style not in cover_pipeline.SKINS:
            raise ValueError("请选择有效的封面画风。")
        if not isinstance(layout, str) or layout not in cover_pipeline.COVER_LAYOUTS:
            raise ValueError("请选择有效的封面版式。")
        store = self.server.store
        try:
            result = cover_pipeline.render_cover_image(
                directory, title=title, subtitle=subtitle, badge=badge, style=style, layout=layout,
                renderer=store.render_runner or cover_webkit.render_still)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            raise APIError(422, "封面生成失败。" + str(exc)[-1000:]) from exc
        preview = project_media_url(project["id"], "cover/cover_9x16.png") + "?v=" + uuid.uuid4().hex
        cover = {key: result[key] for key in ("title", "subtitle", "badge", "style", "layout",
                                               "width", "height", "format")}
        cover["preview_url"] = preview
        updated = store.save({**project, "cover": cover, "updated_at": timestamp()})
        return self.send_json(200, {"cover": cover, "preview_url": preview, "project": updated})

    def make_stills(self, project, directory):
        selection = render_selection(project, self.read_json())
        _, duration = render_inputs(project, directory)
        project = self.save_render_selection(project, selection)
        store = self.server.store
        try:
            paths, times = render_stills(directory, **selection, duration=duration, runner=store.render_runner)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            raise APIError(422, str(exc)[-2400:] or "静帧渲染失败。") from exc
        revision = uuid.uuid4().hex
        frames = [{"url": project_media_url(project["id"], path.relative_to(directory).as_posix()) + "?v=" + revision,
                   "time": time} for path, time in zip(paths, times)]
        key = f"{project['style']}_{project['aspect']}"
        builds = {**project.get("render_stills", {}), key: {"frames": frames, "build_id": project.get("build_id")}}
        store.save({**project, "render_stills": builds, "updated_at": timestamp()})
        return self.send_json(200, {**selection, "stills": frames})

    def start_video(self, project, directory):
        body = self.read_json()
        scope = body.get("scope")
        if scope not in SCOPES:
            raise ValueError("渲染范围须为 preview15 或 full。")
        selection = render_selection(project, body)
        no_subtitle = bool_field(body, "no_subtitle", False)
        pace = body.get("pace")
        if isinstance(pace, str) and pace in {"fast", "standard", "calm"} and project.get("pace") != pace:
            project = self.server.store.save({**project, "pace": pace, "updated_at": timestamp()})
        wav, duration = render_inputs(project, directory)
        project = self.save_render_selection(project, selection)
        job_id = self.server.store.start_video(project, directory, scope, wav, duration, no_subtitle=no_subtitle)
        return self.send_json(202, {"job_id": job_id, "state": "running", "scope": scope})

    def make_revision(self, project, directory, body):
        auto = bool_field(body, "auto_run", False)
        store = self.server.store
        versions = store.revision_status(project["id"])["versions"]
        base = versions[-1] if versions else project
        style, aspect = base.get("style"), base.get("aspect")
        if project.get("sample") or style not in STYLES or aspect not in {"9x16", "16x9"}:
            style = aspect = None
        source = None
        if versions:
            source = (Path(project["video_path"]) if project.get("sample")
                      else directory / "output" / base["filename"])
        order = review_publish.create_revision_order(directory, title=project["title"], style=style, aspect=aspect,
                                                    source=source)
        order_path = order["path"]
        result = {
            "path": str(order_path), "markdown": order["markdown"], "pending_count": order["pending_count"],
            "url": project_media_url(project["id"], order_path.relative_to(directory).as_posix()),
            "frames": [{"path": str(frame),
                        "url": project_media_url(project["id"], frame.relative_to(directory).as_posix())}
                       for frame in order["frames"]],
        }
        if not auto:
            return self.send_json(200, result)
        if project.get("sample"):
            return self.send_json(200, {**result, "auto_run": False, "message": "样例支持复制返修单。"})
        if not order["pending_count"] or not versions or not style:
            return self.send_json(409, {**result, "error": "已保存工单，自动返修需要完整成片和待修改批注。"})
        if base.get("build_id") != project.get("build_id"):
            return self.send_json(409, {**result, "error": "已保存工单，请先用当前声音生成完整成片。"})
        wav, duration = render_inputs(project, directory)
        job_id = store.start_revision(project, directory, order, base, wav, duration)
        return self.send_json(202, {**result, "auto_run": True, "job_id": job_id, "state": "dispatching_codex"})

    def publish_project(self, project, directory, body):
        store = self.server.store
        options = {"draft_root": store.draft_root} if store.draft_root is not None else {}
        try:
            result = review_publish.build_publish_package(
                directory, project, mode=body.get("mode", project.get("mode", "daily")),
                install_to_jianying=bool_field(body, "install_to_jianying", False),
                pad_short=bool_field(body, "pad_short", True), settings_path=store.settings_path, **options)
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr
            if isinstance(detail, bytes):
                detail = detail.decode("utf-8", errors="replace")
            raise APIError(422, "媒体处理失败。" + (detail or "")[-1400:]) from exc
        result["urls"] = {key: project_media_url(project["id"], Path(path).relative_to(directory).as_posix())
                          for key, path in result["files"].items() if Path(path).is_file()}
        return self.send_json(200, result)

    def media_path(self, path, query):
        preview = STYLE_PREVIEWS.get(path)
        if preview and preview.resolve() == preview:
            return preview
        cover = COVER_MEDIA.fullmatch(path)
        if cover:
            store = self.server.store
            store.get(cover[1])
            candidate = store.directory(cover[1]) / "cover" / "cover_9x16.png"
            if candidate.resolve() == candidate:
                return candidate
        render = RENDER_MEDIA.fullmatch(path)
        if render:
            project_id, relative = render.groups()
            store = self.server.store
            store.get(project_id)
            candidate = store.directory(project_id) / relative
            if candidate.resolve() == candidate:
                return candidate
        delivery = DELIVERY_MEDIA.fullmatch(path)
        if delivery:
            project_id, relative = delivery.groups()
            store = self.server.store
            store.get(project_id)
            parts = relative.split("/")
            if (all(part and not part.startswith(".") and "\\" not in part and "\x00" not in part for part in parts)
                    and Path(parts[-1]).suffix.lower() in DELIVERY_SUFFIXES):
                candidate = store.directory(project_id).joinpath(*parts)
                if candidate.resolve() == candidate and candidate.is_file():
                    return candidate
        sample = SAMPLE_MEDIA.fullmatch(path)
        if sample:
            project_id, file = sample.groups()
            source = SAMPLES[project_id][1 if file == "video.mp4" else 2]
            if source.resolve() == FILMS.resolve() / source.name:
                return source
        match = PROJECT_MEDIA.fullmatch(path)
        if match:
            project_id, file = match.groups()
            store = self.server.store
            project = store.get(project_id)
            base = store.directory(project_id) / "audio"
            if file == "audio_preview.wav" or file.startswith("line_"):
                versions = parse_qs(query).get("v", [project.get("build_id")])
                if len(versions) != 1 or not versions[0] or not re.fullmatch(PROJECT_ID, versions[0]):
                    raise APIError(404, "声音小样不存在。")
                candidate = base / "builds" / versions[0] / file
            else:
                if (project.get("uploaded_voice") or {}).get("file") != file:
                    raise APIError(404, "口播文件不存在。")
                candidate = base / file
            resolved = candidate.resolve()
            if resolved == candidate:
                return resolved
        raise APIError(404, "媒体路径不存在。")

    def serve_file(self, path, *, ranged=False, attachment=False):
        try:
            stream = path.open("rb")
        except (FileNotFoundError, IsADirectoryError):
            raise APIError(404, "文件不存在。") from None
        with stream:
            size = os.fstat(stream.fileno()).st_size
            start, end, status = 0, size - 1, 200
            if ranged and self.headers.get("Range"):
                interval = self.get_range(size)
                if interval is None:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start, end = interval
                status = 206

            self.send_response(status)
            media_type = MIME.get(path.suffix.lower(), mimetypes.guess_type(str(path))[0])
            if media_type and media_type.startswith("text/"):
                media_type += "; charset=utf-8"
            self.send_header("Content-Type", media_type or "application/octet-stream")
            if attachment:
                self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if ranged:
                self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            if path.suffix == ".html":
                inline_styles = "; style-src-attr 'unsafe-inline'" if path == ROOT / "web/index.html" else ""
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"
                                 + inline_styles)
            self.end_headers()
            if self.command == "HEAD":
                return
            stream.seek(start)
            remaining = end - start + 1
            while remaining:
                data = stream.read(min(remaining, 64 * 1024))
                if not data:
                    break
                self.wfile.write(data)
                remaining -= len(data)

    def get_range(self, size):
        match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", self.headers["Range"].strip(), re.I)
        if not match or size == 0 or not any(match.groups()):
            return None
        first, last = match.groups()
        if not first:
            length = int(last)
            return (max(0, size - length), size - 1) if length else None
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
        return (start, end) if start <= end else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8899)
    parser.add_argument("--state-dir", type=Path, default=ROOT, help="Project data root, used for isolated tests")
    args = parser.parse_args()
    state = args.state_dir.resolve()
    if state != ROOT and ROOT not in state.parents:
        parser.error("--state-dir must be inside the console workspace")
    store = ProjectStore(state)
    with ThreadingHTTPServer((os.environ.get("CONSOLE_HOST", "127.0.0.1"), args.port), Handler) as service:
        service.store = store
        print(f"制片总控台  http://127.0.0.1:{service.server_port}", flush=True)
        try:
            service.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
