"""导出剪映可编辑草稿、FCPXML 时间线和手动分轨包。"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

if __package__:
    from .suibian_guard import BADGE_NAME, BADGE_SECONDS, badge_position, create_badge
    from .suibian_guard import media_stream, probe, run_media, stream_duration, video_fps, video_size
else:
    from suibian_guard import BADGE_NAME, BADGE_SECONDS, badge_position, create_badge
    from suibian_guard import media_stream, probe, run_media, stream_duration, video_fps, video_size

DRAFT_ROOT = Path.home() / "Movies/JianyingPro/User Data/Projects/com.lveditor.draft"
DRAFT_FOLDER = "剪映草稿_可直接拷入"
TRACKS = {
    "V1": ("video", "主画面"), "V2": ("video", "动画叠轨"), "T1": ("text", "可编辑字幕"),
    "A1": ("audio", "口播"), "A2": ("audio", "BGM"), "A3": ("audio", "音效"),
}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"}
FULL = (0.0, 0.0, 1.0)
PIP = (0.58, -0.55, 0.36)


def us(seconds):
    return int(round(float(seconds) * 1_000_000))


def uid():
    return str(uuid.uuid4()).upper()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def load_timeline(path):
    if not path:
        return {}
    path = Path(path)
    if path.suffix.lower() == ".json":
        return read_json(path)
    source = path.read_text(encoding="utf-8-sig")
    start = re.search(r"\bwindow\.TL\s*=\s*(?=\{)", source)
    if not start:
        raise ValueError(f"时间轴须以 JSON 对象定义 window.TL：{path}")
    return json.JSONDecoder().raw_decode(source[start.end():])[0]


def srt_stamp(value):
    ms = round(value / 1000)
    seconds, ms = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{ms:03}"


def read_srt(path):
    def parse(stamp):
        hours, minutes, tail = stamp.replace(",", ".").split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(tail)

    cues = []
    for block in re.split(r"\n[ \t]*\n", Path(path).read_text(encoding="utf-8-sig").strip()):
        lines = block.splitlines()
        index = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if index is not None:
            start, end = lines[index].split("-->", 1)
            cues.append({"start": parse(start.strip()), "end": parse(end.split()[0]),
                         "text": "\n".join(lines[index + 1:])})
        elif block:
            raise ValueError(f"SRT 时间行格式有误：{block[:80]}")
    return cues


def rows_from(path, *keys):
    path = Path(path)
    data = read_json(path)
    if isinstance(data, dict):
        data = next((data[key] for key in keys if key in data), None)
    if not isinstance(data, list):
        raise ValueError(f"找不到片段列表：{path}")
    for row in data:
        row = dict(row)
        for key in ("file", "path", "audio_path", "sfx_path", "video"):
            if row.get(key):
                row[key] = str((path.parent / row[key]).resolve())
        yield row


@dataclass(frozen=True)
class Media:
    path: Path
    kind: str
    duration: int
    width: int = 0
    height: int = 0
    fps: Fraction = Fraction(30)
    channels: int = 0
    sample_rate: int = 0


@dataclass(frozen=True)
class Clip:
    start: int
    end: int
    media: Media | None = None
    source: int = 0
    name: str = ""
    volume: float = 1.0
    transform: tuple = FULL
    layer: int = 0

    @property
    def duration(self):
        return self.end - self.start


@dataclass
class Edit:
    width: int
    height: int
    fps: Fraction
    duration: int
    tracks: dict = field(default_factory=lambda: {key: [] for key in TRACKS})
    hide_subtitles: bool = False

    def lanes(self):
        for key, clips in self.tracks.items():
            lanes = [[]]
            for layer in sorted({c.layer for c in clips}):
                layer_lanes = [[]]
                for clip in sorted((c for c in clips if c.layer == layer), key=lambda c: c.start):
                    lane = next((lane for lane in layer_lanes if not lane or lane[-1].end <= clip.start), None)
                    if lane is None:
                        lane = []
                        layer_lanes.append(lane)
                    lane.append(clip)
                if lanes == [[]]:
                    lanes = layer_lanes
                else:
                    lanes.extend(layer_lanes)
            for index, lane in enumerate(lanes):
                suffix = f".{index + 1}" if index else ""
                yield key, f"{key}{suffix} {TRACKS[key][1]}", lane


def inspect_media(path, kind):
    path = Path(path).resolve(strict=True)
    if kind == "video" and path.suffix.lower() in IMAGE_EXTENSIONS:
        from PIL import Image
        with Image.open(path) as image:
            w, h = image.size
        return Media(path, "photo", us(10800), w, h)
    data = probe(path)
    stream = media_stream(data, kind)
    if stream is None:
        raise ValueError(f"素材没有 {kind} 流：{path}")
    sound = media_stream(data, "audio") or {}
    width, height = video_size(stream) if kind == "video" else (0, 0)
    rate = video_fps(stream) if kind == "video" else Fraction(30)
    return Media(path, kind, us(stream_duration(data, stream)), width, height, rate,
                 int(sound.get("channels", 0)), int(sound.get("sample_rate", 0)))


def build_edit(*, video=None, aroll=None, timeline=None, srt=None, vo=None, vo_timeline=None,
               bgm=None, sfx_events=None, sfx_stem=None, badge=None, aspect=None,
               duration=None, hide_subtitles=False, hold_path=None, font_path=None):
    timeline = timeline or {}
    if not (video or aroll):
        raise ValueError("请提供动画 MP4 或真人视频")
    main = inspect_media(aroll or video, "video")
    animation = inspect_media(video, "video") if video and aroll else (main if video else None)
    natural = main.duration
    target = us(duration) if duration is not None else natural
    if target <= 0:
        raise ValueError("工程片长必须大于零")
    dims = {None: (main.width, main.height), "9x16": (1080, 1920), "16x9": (1920, 1080)}
    edit = Edit(*dims[aspect], main.fps, target, hide_subtitles=hide_subtitles)
    media_cache = {}

    def add(key, media, start, end, source=0, name="", volume=1.0, transform=FULL, layer=0):
        if source < 0 or not math.isfinite(volume) or volume < 0:
            raise ValueError(f"源时间或音量无效：{name or media.path}")
        if start < 0:
            source -= start
            start = 0
        end = min(end, target, start + media.duration - source)
        if end > start:
            edit.tracks[key].append(Clip(start, end, media, source, name or media.path.name,
                                         volume, transform, layer))

    shots = timeline.get("shots", [])
    # Use the real source end for the final frame rather than leaving a fractional-frame hole.
    if aroll or not shots:
        add("V1", main, 0, natural, volume=0.0)
    else:
        cursor = 0
        ordered = sorted(shots, key=lambda shot: shot["start"])
        for index, shot in enumerate(ordered):
            start = max(cursor, us(shot["start"]))
            end = min(natural, us(shot["end"]))
            if index == len(ordered) - 1 and natural - end <= us(1 / main.fps):
                end = natural
            if end <= start:
                continue
            if start > cursor:
                add("V1", main, cursor, start, cursor, volume=0.0)
            name = shot.get("title") or f"镜头 {index + 1}"
            add("V1", main, start, end, start, name, volume=0.0)
            cursor = end
        add("V1", main, cursor, natural, cursor, volume=0.0)

    for shot in shots:
        start, end = us(shot["start"]), us(shot["end"])
        mode = shot.get("mode") or shot.get("shot_mode") or shot.get("镜头模式") or "动画"
        broll_file = shot.get("file") or shot.get("path") or shot.get("video")
        broll = animation if aroll else None
        if broll_file:
            key = str(Path(broll_file).resolve())
            if key not in media_cache:
                media_cache[key] = inspect_media(broll_file, "video")
            broll = media_cache[key]
        if broll and mode in ("动画", "画中画"):
            origin = us(shot.get("source_start", 0 if broll_file else shot["start"]))
            add("V2", broll, start, end, origin, shot.get("title", ""), volume=0.0)
        if aroll and broll and mode == "画中画":
            add("V2", main, start, min(end, start + broll.duration - origin), start,
                "真人画中画", volume=0.0, transform=PIP, layer=1)
    if aroll and animation and not shots:
        add("V2", animation, 0, target, volume=0.0)

    if target > natural:
        if not hold_path:
            raise ValueError("延长工程须提供片尾定格素材的输出路径")
        seek = max(0, natural / 1e6 - 1.5 / float(main.fps))
        run_media("ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", seek,
                  "-i", main.path, "-frames:v", 1, "-update", 1, hold_path)
        add("V1", inspect_media(hold_path, "video"), natural, target, name="片尾定格", volume=0.0)

    if badge:
        badge = Path(badge)
        if not badge.is_file():
            create_badge(badge, edit.width, font_path)
        photo = inspect_media(badge, "video")
        x, y = badge_position(edit.width, edit.height, photo.width, photo.height)
        scale = max(photo.width / edit.width, photo.height / edit.height)
        position = ((2 * x + photo.width) / edit.width - 1,
                    1 - (2 * y + photo.height) / edit.height, scale)
        add("V2", photo, 0, us(BADGE_SECONDS), name="抖音随变AI生成",
            volume=0.0, transform=position, layer=2)

    cues = read_srt(srt) if srt else timeline.get("cues", [])
    for cue in cues:
        start = max(0, us(cue.get("start", cue.get("show"))))
        end = min(target, us(cue.get("end", cue.get("hide"))))
        text = str(cue.get("text", "")).strip()
        if end > start and text:
            edit.tracks["T1"].append(Clip(start, end, name=text))

    def add_audio(key, path, start=0, end=target, source=0, name="", volume=1.0):
        cache_key = ("audio", str(Path(path).resolve()))
        if cache_key not in media_cache:
            media_cache[cache_key] = inspect_media(path, "audio")
        add(key, media_cache[cache_key], start, end, source, name, volume)

    def add_rows(key, path, aliases):
        for row in rows_from(path, *aliases):
            media_path = next((row[k] for k in ("file", "path", "audio_path", "sfx_path") if row.get(k)), None)
            if not media_path:
                raise ValueError(f"片段缺少音频文件路径：{path}")
            start = us(row.get("start", row.get("time", row.get("start_sec", 0))))
            end = us(row["end"]) if "end" in row else target
            for length in ("duration", "duration_sec", "dur"):
                if "end" not in row and length in row:
                    end = start + us(row[length])
                    break
            volume = (10 ** (float(row["gain_db"]) / 20) if "gain_db" in row
                      else float(row.get("volume", row.get("gain", 1))))
            add_audio(key, media_path, start, end, us(row.get("source_start", 0)),
                      row.get("name", row.get("label", row.get("text", ""))), volume)

    if vo_timeline:
        add_rows("A1", vo_timeline, ("lines", "segments", "clips"))
    elif vo:
        add_audio("A1", vo)
    elif aroll and main.channels:
        add_audio("A1", aroll)
    if bgm:
        add_audio("A2", bgm, volume=0.35)
    if sfx_events:
        add_rows("A3", sfx_events, ("events", "sfx_events", "clips"))
    elif sfx_stem:
        add_audio("A3", sfx_stem)
        print("音效只有总轨，已保留为一段。提供 SFX 事件表可单独编辑各处音效。", file=sys.stderr)
    return edit


def draft_material(media, path):
    record = {"id": uid(), "type": media.kind if media.kind != "audio" else "extract_music",
              "path": str(path), "duration": media.duration, "category_name": "local",
              "category_id": "", "local_material_id": uid()}
    if media.kind == "audio":
        record.update(name=path.name, music_id=record["id"], app_id=0, check_flag=3,
                      copyright_limit_type="none", material_id="", resource_id="",
                      source_platform=0, wave_points=[])
        record["local_material_id"] = record["id"]
    else:
        crop = {"upper_left_x": 0, "upper_left_y": 0, "upper_right_x": 1, "upper_right_y": 0,
                "lower_left_x": 0, "lower_left_y": 1, "lower_right_x": 1, "lower_right_y": 1}
        record.update(material_name=path.name, width=media.width, height=media.height,
                      has_audio=bool(media.channels), check_flag=63487, crop=crop, crop_ratio="free",
                      crop_scale=1.0, audio_fade=None, extra_type_option=0, material_id=record["id"], media_path="",
                      source_platform=0, formula_id="", reverse_path="", intensifies_path="")
    return record


def text_material(text):
    solid = {"alpha": 1.0, "color": [1.0, 1.0, 1.0]}
    style = {"range": [0, len(text.encode("utf-16-le")) // 2], "size": 8.0,
             "bold": True, "italic": False, "underline": False,
             "fill": {"alpha": 1.0, "content": {"render_type": "solid", "solid": solid}},
             "strokes": [{"width": 0.08, "content": {"solid": {"alpha": 1.0, "color": [0, 0, 0]}}}]}
    return {"id": uid(), "content": json.dumps({"text": text, "styles": [style]}, ensure_ascii=False),
            "type": "subtitle", "alignment": 1, "typesetting": 0, "letter_spacing": 0,
            "line_spacing": 0.02, "line_feed": 1, "line_max_width": 0.86,
            "force_apply_line_max_width": False, "check_flag": 15, "global_alpha": 1.0}


def time_range(start, duration):
    return {"start": start, "duration": duration}


def draft_content(edit, media_paths, name):
    categories = """ai_translates audio_balances audio_effects audio_fades audio_track_indexes audios
    beats canvases chromas color_curves digital_humans drafts effects flowers green_screens handwrites
    hsl images log_color_wheels loudnesses manual_deformations masks material_animations material_colors
    multi_language_refs placeholders plugin_effects primary_color_wheels realtime_denoises shapes
    smart_crops smart_relights sound_channel_mappings speeds stickers tail_leaders text_templates texts
    time_marks transitions video_effects video_trackings videos vocal_beautifys vocal_separations"""
    materials = {category: [] for category in categories.split()}
    records = {media: draft_material(media, path) for media, path in media_paths.items()}
    for media, record in records.items():
        materials["audios" if media.kind == "audio" else "videos"].append(record)
    tracks = []
    canvas = {"id": uid(), "type": "canvas_color", "color": "", "blur": 0.0,
              "image": "", "image_id": "", "image_name": "", "source_platform": 0, "team_id": ""}
    materials["canvases"].append(canvas)
    for order, (key, track_name, clips) in enumerate(edit.lanes()):
        kind = TRACKS[key][0]
        index = (0 if key == "V1" else 10000 if key == "T1" else 1 if key == "V2" else 0) + order
        visible = not (key == "T1" and edit.hide_subtitles)
        segments = []
        for clip in clips:
            speed = {"id": uid(), "type": "speed", "curve_speed": None, "mode": 0, "speed": 1.0}
            material = records.get(clip.media)
            refs = []
            if kind == "text":
                material = text_material(clip.name)
                materials["texts"].append(material)
            else:
                materials["speeds"].append(speed)
                refs.append(speed["id"])
            if kind == "video":
                refs.append(canvas["id"])
            x, y, scale = (0, -0.76, 1.0) if kind == "text" else clip.transform
            transform = {"alpha": 1.0, "flip": {"horizontal": False, "vertical": False},
                         "rotation": 0.0, "scale": {"x": scale, "y": scale},
                         "transform": {"x": x, "y": y}}
            segments.append({
                "id": uid(), "material_id": material["id"], "extra_material_refs": refs,
                "target_timerange": time_range(clip.start, clip.duration),
                "source_timerange": None if kind == "text" else time_range(clip.source, clip.duration),
                "clip": None if kind == "audio" else transform, "hdr_settings": None,
                "uniform_scale": {"on": True, "value": 1.0}, "speed": 1.0,
                "volume": clip.volume, "last_nonzero_volume": clip.volume or 1.0,
                "render_index": index, "track_render_index": index, "track_attribute": 0,
                "visible": visible, "reverse": False, "is_tone_modify": False,
                "enable_adjust": True, "enable_color_curves": True, "enable_color_wheels": True,
                "enable_lut": True, "enable_smart_color_adjust": False,
                "common_keyframes": [], "keyframe_refs": [],
            })
        tracks.append({"id": uid(), "name": track_name, "type": kind, "flag": 0, "attribute": 0,
                       "is_default_name": False, "segments": segments})
    platform = {"app_id": 3704, "app_source": "lv", "app_version": "5.9.0", "os": "mac"}
    config = {"maintrack_adsorb": False, "subtitle_sync": True, "video_mute": False,
              "material_save_mode": 0, "export_range": None, "attachment_info": [],
              "lyrics_sync": True, "subtitle_taskinfo": [], "lyrics_taskinfo": [],
              "adjust_max_index": 1, "combination_max_index": 1, "sticker_max_index": 1}
    return {"id": uid(), "name": name, "version": 360000, "new_version": "110.0.0",
            "duration": edit.duration, "fps": float(edit.fps),
            "canvas_config": {"width": edit.width, "height": edit.height, "ratio": "original"},
            "color_space": 0, "config": config, "cover": None, "create_time": 0, "update_time": 0,
            "source": "default", "platform": platform, "last_modified_platform": dict(platform),
            "materials": materials, "tracks": tracks, "keyframe_graph_list": [],
            "keyframes": {k: [] for k in ("adjusts", "audios", "effects", "filters", "handwrites",
                                         "stickers", "texts", "videos")},
            "extra_info": None, "group_container": None, "mutable_config": None,
            "free_render_index_mode_on": False, "render_index_track_mode_on": False,
            "relationships": [], "retouch_cover": None, "static_cover_image_path": "", "time_marks": None}


def draft_meta(content, folder, resource_folder=None):
    tm = us(time.time())
    groups = [{"type": t, "value": []} for t in (0, 1, 2, 3, 6, 7, 8)]
    paths = set()
    for kind in ("videos", "audios"):
        for item in content["materials"][kind]:
            path = Path(item["path"])
            paths.add(path)
            groups[0]["value"].append({
                "id": item["local_material_id"], "file_Path": str(path),
                "extra_info": path.name, "duration": item["duration"], "type": 0,
                "metetype": "music" if kind == "audios" else item["type"],
                "width": item.get("width", 0), "height": item.get("height", 0),
                "create_time": tm // 1_000_000, "import_time": tm // 1_000_000, "import_time_ms": tm,
                "enter_from": 0, "item_source": 1, "md5": "",
                "roughcut_time_range": time_range(-1, -1),
                "sub_time_range": time_range(-1, -1),
            })
    size = sum((resource_folder / path.name if resource_folder else path).stat().st_size for path in paths)
    return {"draft_id": content["id"], "draft_name": folder.name, "draft_cover": "draft_cover.jpg",
            "draft_fold_path": str(folder), "draft_root_path": str(folder.parent),
            "draft_new_version": "", "draft_materials": groups, "draft_materials_copied_info": [],
            "draft_timeline_materials_size_": size, "draft_is_cloud_temp_draft": False,
            "draft_is_invisible": False, "draft_type": "", "draft_removable_storage_device": "",
            "draft_segment_extra_info": [], "draft_cloud_materials": [],
            "tm_draft_cloud_completed": "", "tm_draft_cloud_modified": 0,
            "tm_draft_create": tm, "tm_draft_modified": tm, "tm_draft_removed": 0,
            "tm_duration": content["duration"]}


def rational(seconds):
    return (f"{seconds.numerator}/{seconds.denominator}s" if seconds.denominator != 1
            else f"{seconds.numerator}s")


def export_fcpxml(edit, paths, name, output):
    frame = 1 / edit.fps

    def frames(us_value):
        return round(Fraction(us_value, 1_000_000) / frame)

    def asset_time(value, media):
        return (round(Fraction(value, 1_000_000) * media.fps) / media.fps
                if media.kind == "video" else Fraction(value, 1_000_000))

    root = ET.Element("fcpxml", version="1.10")
    resources = ET.SubElement(root, "resources")
    ET.SubElement(resources, "format", id="r0", frameDuration=rational(frame),
                  width=str(edit.width), height=str(edit.height))
    ET.SubElement(resources, "effect", id="rTitle", name="Basic Title",
                  uid=".../Titles.localized/Bumper:Opener.localized/Basic Title.localized/Basic Title.moti")
    refs = {}
    for i, (media, path) in enumerate(paths.items(), 1):
        ref = f"rAsset{i}"
        refs[media] = ref
        attrs = {"id": ref, "name": path.name, "start": "0s",
                 "duration": "0s" if media.kind == "photo" else rational(asset_time(media.duration, media))}
        if media.kind != "audio":
            fmt = f"rFormat{i}"
            opts = {"frameDuration": rational(1 / media.fps)} if media.kind == "video" else {}
            ET.SubElement(resources, "format", id=fmt, width=str(media.width), height=str(media.height), **opts)
            attrs.update(hasVideo="1", format=fmt)
        if media.channels:
            attrs.update(hasAudio="1", audioSources="1", audioChannels=str(media.channels),
                         audioRate=str(media.sample_rate))
        asset = ET.SubElement(resources, "asset", **attrs)
        ET.SubElement(asset, "media-rep", kind="original-media", src=path.as_uri())
    event = ET.SubElement(root, "event", name=name)
    project = ET.SubElement(event, "project", name=name)
    total = max(1, frames(edit.duration)) * frame
    seq = ET.SubElement(project, "sequence", format="r0", duration=rational(total),
                        tcStart="0s", tcFormat="NDF", audioLayout="stereo", audioRate="48k")
    spine = ET.SubElement(seq, "spine")

    def asset_clip(parent, clip, offset, start, length, **extra):
        media = clip.media
        tag = "video" if media.kind == "photo" else "asset-clip"
        node = ET.SubElement(parent, tag, name=clip.name, ref=refs[media], offset=rational(offset),
                             start=rational(start), duration=rational(length), **extra)
        x, y, scale = clip.transform
        if media.kind != "audio" and clip.transform != FULL:
            ET.SubElement(node, "adjust-transform", position=f"{x * edit.width / edit.height * 50:.6f} {y * 50:.6f}",
                          scale=f"{scale:.8f} {scale:.8f}")
        if media.channels and clip.volume != 1:
            db = f"{20 * math.log10(clip.volume):.3f}" if clip.volume else "-96"
            ET.SubElement(node, "adjust-volume", amount=db + "dB")
        return node

    parents = []
    cursor = Fraction(0)

    def gap(start, end):
        node = ET.SubElement(spine, "gap", name="Gap", offset=rational(start), start="0s",
                             duration=rational(end - start))
        parents.append((start, end, Fraction(0), node))

    for clip in sorted(edit.tracks["V1"], key=lambda item: item.start):
        start, end = frames(clip.start) * frame, frames(clip.end) * frame
        if end <= start:
            continue
        if cursor < start:
            gap(cursor, start)
        source = asset_time(clip.source, clip.media)
        node = asset_clip(spine, clip, start, source, end - start)
        parents.append((start, end, source, node))
        cursor = end
    if cursor < total:
        gap(cursor, total)
    positive = negative = title_number = 0
    for key, _, clips in edit.lanes():
        if key == "V1":
            continue
        audio = TRACKS[key][0] == "audio"
        if audio:
            negative -= 1
            lane = str(negative)
        else:
            positive += 1
            lane = str(positive)
        for clip in clips:
            if audio:
                start = Fraction(clip.start, 1_000_000)
                end = min(Fraction(clip.end, 1_000_000), total)
            else:
                start, end = frames(clip.start) * frame, frames(clip.end) * frame
            if end <= start:
                continue
            base, _, base_source, parent = next(p for p in parents if p[0] <= start < p[1])
            offset = base_source + start - base
            if key == "T1":
                title_number += 1
                style_id = f"ts{title_number}"
                node = ET.SubElement(parent, "title", name=clip.name, ref="rTitle", lane=lane,
                                     offset=rational(offset), start="0s", duration=rational(end - start),
                                     enabled="0" if edit.hide_subtitles else "1")
                displayed = ET.SubElement(node, "text")
                ET.SubElement(displayed, "text-style", ref=style_id).text = clip.name
                style = ET.SubElement(node, "text-style-def", id=style_id)
                ET.SubElement(style, "text-style", font="Helvetica", fontSize="44", bold="1",
                              fontColor="1 1 1 1", strokeColor="0 0 0 1", strokeWidth="3", alignment="center")
                ET.SubElement(node, "adjust-transform", position="0 -38")
            else:
                role = {"A1": "dialogue", "A2": "music", "A3": "effects"}.get(key)
                extra = {"audioRole": role} if role else {}
                asset_clip(parent, clip, offset, asset_time(clip.source, clip.media), end - start,
                           lane=lane, **extra)
    ET.indent(root)
    output.write_bytes(b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' +
                       ET.tostring(root, encoding="utf-8") + b"\n")


def write_srt(path, clips):
    clips = sorted(clips, key=lambda c: c.start)
    path.write_text("".join(f"{i}\n{srt_stamp(c.start)} --> {srt_stamp(c.end)}\n{c.name}\n\n"
                            for i, c in enumerate(clips, 1)), encoding="utf-8")


def manual_pack(edit, output, resources):
    output.mkdir(parents=True, exist_ok=True)
    files = {}
    rows = ["轨道\t素材\t时间轴开始(us)\t源开始(us)\t时长(us)\t音量\t片段名称"]
    for key, track_name, clips in edit.lanes():
        for clip in clips:
            if not clip.media:
                continue
            packed = resources[clip.media]
            dest = output / f"{key} {TRACKS[key][1]}" / packed.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                shutil.copyfile(packed, dest)
            files.setdefault(clip.media, dest)
            label = clip.name.replace("\t", " ").replace("\n", " ")
            rows.append(f"{track_name}\t{dest.relative_to(output)}\t{clip.start}\t{clip.source}"
                        f"\t{clip.duration}\t{clip.volume:g}\t{label}")
    write_srt(output / "字幕.srt", edit.tracks["T1"])
    if edit.hide_subtitles:
        rows.append("# 原画面已有烧录字幕，需替换无字幕画面后开启编辑字幕。")
    (output / "分轨摆放说明.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    return files


def atomic_json(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".dashi-json-") as temp:
        staged = Path(temp) / path.name
        write_json(staged, data)
        staged.replace(path)


def install_draft(source, root=DRAFT_ROOT):
    source, root = Path(source).resolve(strict=True), Path(root).resolve(strict=True)
    source_content = read_json(source / "draft_content.json")
    target = root / source.name
    registry_file = root / "root_meta_info.json"
    with (root / ".dashi_draft_install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if subprocess.run(["pgrep", "-ix", "JianyingPro"], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0:
            raise ValueError("剪映仍在运行，请退出后再注册")
        registry = read_json(registry_file) if registry_file.exists() else {"all_draft_store": [], "draft_ids": 0}
        entries = registry["all_draft_store"]
        for entry in entries:
            if Path(entry["draft_fold_path"]) == target:
                if entry["draft_id"] == source_content["id"]:
                    return target
                raise ValueError(f"剪映已有同名草稿：{target}")
        if target.is_symlink():
            raise ValueError(f"剪映草稿目标是符号链接：{target}")
        copied = target != source
        if copied and target.exists():
            raise ValueError(f"剪映已有同名目录：{target}")
        backup = registry_file.with_suffix(registry_file.suffix + ".bak_before_dashi")
        if registry_file.exists() and not backup.exists():
            old_bytes = registry_file.read_bytes()
            with tempfile.TemporaryDirectory(dir=root, prefix=".dashi-backup-") as temp:
                staged_backup = Path(temp) / backup.name
                staged_backup.write_bytes(old_bytes)
                os.link(staged_backup, backup)
        if copied:
            with tempfile.TemporaryDirectory(dir=root, prefix=".dashi-install-") as temp:
                staged = Path(temp) / target.name
                shutil.copytree(source, staged)
                staged.rename(target)
        try:
            for kind in ("videos", "audios"):
                for item in source_content["materials"][kind]:
                    item["path"] = str(target / "Resources" / Path(item["path"]).name)
            meta = draft_meta(source_content, target)
            for filename, document in (("draft_content.json", source_content), ("draft_info.json", source_content),
                                       ("draft_meta_info.json", meta)):
                atomic_json(target / filename, document)
            entry = {key: meta[key] for key in ("draft_id", "draft_name", "draft_fold_path", "draft_root_path",
                                                "draft_new_version", "draft_type", "tm_draft_create",
                                                "tm_draft_modified", "tm_draft_removed", "tm_duration")}
            entry.update(draft_cover=str(target / "draft_cover.jpg"), draft_json_file=str(target / "draft_info.json"),
                         draft_timeline_materials_size=meta["draft_timeline_materials_size_"],
                         draft_is_invisible=False, draft_is_cloud_temp_draft=False, cloud_draft_cover=False,
                         cloud_draft_sync=False, streaming_edit_draft_ready=True)
            entries.insert(0, entry)
            registry["draft_ids"] = int(registry.get("draft_ids", 0)) + 1
            registry["root_path"] = str(root)
            atomic_json(registry_file, registry)
        except Exception:
            if copied:
                shutil.rmtree(target)
            raise
    return target


def try_install(source, root=DRAFT_ROOT):
    try:
        print(f"已注册剪映草稿　{install_draft(source, root)}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        command = shlex.join(["cp", "-Rn", str(source), str(root)])
        register = shlex.join(["python3", "-B", str(Path(__file__).resolve()), "--register-draft",
                               str(root / source.name), "--draft-root", str(root)])
        print(f"草稿已在项目内生成，剪映注册未完成　{exc}\n{command}\n{register}", file=sys.stderr)


def export_project(edit, output_dir, name, install=False, draft_root=DRAFT_ROOT):
    if not name.strip() or name in (".", "..") or any(c in name for c in ("/", "\\", "\0", "\n")):
        raise ValueError("草稿名不能为空或含路径分隔符")
    output = Path(output_dir).resolve()
    draft = output / DRAFT_FOLDER / name
    manual = output / "剪映手动分轨包"
    xml = output / "工程导出.fcpxml"
    for target in (draft, manual, xml):
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"已有交付文件，请换一个输出目录：{target}")
    draft.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output, prefix=".export-") as temp:
        temp = Path(temp)
        work_draft = temp / "draft"
        store = work_draft / "Resources"
        store.mkdir(parents=True)
        media_paths = {}
        for clips in edit.tracks.values():
            for clip in clips:
                media = clip.media
                if media and media not in media_paths:
                    media_path = store / f"{len(media_paths) + 1:03d}_{media.path.name}"
                    if media.kind == "audio" and media.path.suffix.lower() != ".wav":
                        media_path = media_path.with_suffix(".wav")
                        run_media("ffmpeg", "-nostdin", "-v", "error", "-y", "-i", media.path,
                                  "-map", "0:a:0", "-c:a", "pcm_s16le", media_path)
                    else:
                        shutil.copyfile(media.path, media_path)
                    media_paths[media] = media_path
        final_paths = {media: draft / "Resources" / path.name for media, path in media_paths.items()}
        content = draft_content(edit, final_paths, name)
        first = min(edit.tracks["V1"], key=lambda clip: clip.start)
        run_media("ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", first.source / 1e6,
                  "-i", first.media.path, "-vf", "scale=480:480:force_original_aspect_ratio=decrease",
                  "-frames:v", 1, "-update", 1, work_draft / "draft_cover.jpg")
        manual_paths = manual_pack(edit, temp / "manual", media_paths)
        export_fcpxml(edit, {media: manual / path.relative_to(temp / "manual")
                             for media, path in manual_paths.items()}, name, temp / xml.name)
        write_json(work_draft / "draft_content.json", content)
        write_json(work_draft / "draft_info.json", content)
        write_json(work_draft / "draft_meta_info.json", draft_meta(content, draft, store))
        work_draft.rename(draft)
        moved_manual = False
        try:
            (temp / "manual").rename(manual)
            moved_manual = True
            os.link(temp / xml.name, xml)
        except Exception:
            shutil.rmtree(draft)
            if moved_manual:
                shutil.rmtree(manual)
            raise
    print(f"剪映草稿　{draft}\nFCPXML　{xml}\n手动分轨包　{manual}")
    if install:
        try_install(draft, draft_root)
    return draft


def add_media_args(parser):
    for name in ("video", "aroll", "timeline", "srt", "vo", "vo-timeline", "bgm", "sfx-events", "sfx-stem", "font"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--aspect", choices=("9x16", "16x9"))
    parser.add_argument("--video-has-subtitles", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--install-to-jianying", action="store_true")


def resolve_shots(timeline, base):
    for shot in timeline.get("shots", []):
        for key in ("file", "path", "video"):
            if shot.get(key):
                shot[key] = str((base / shot[key]).resolve())
    return timeline


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_media_args(parser)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--name", default="大师流视频")
    parser.add_argument("--mode", choices=("daily", "suibian"), default="daily")
    parser.add_argument("--badge", type=Path)
    parser.add_argument("--duration", type=float, help="工程片长，可与角标成片时长一致")
    parser.add_argument("--draft-root", type=Path, default=DRAFT_ROOT)
    parser.add_argument("--register-draft", type=Path, help="安装或注册一份已有草稿")
    args = parser.parse_args()
    try:
        if args.register_draft:
            print(f"已注册剪映草稿　{install_draft(args.register_draft, args.draft_root)}")
            return 0
        if not args.output_dir:
            parser.error("请指定 --output-dir")
        args.output_dir.mkdir(parents=True, exist_ok=True)
        timeline = load_timeline(args.timeline)
        if args.timeline:
            resolve_shots(timeline, args.timeline.resolve().parent)
        badge = (args.badge or args.output_dir / BADGE_NAME) if args.mode == "suibian" else None
        with tempfile.TemporaryDirectory(dir=args.output_dir, prefix=".stills-") as temp:
            edit = build_edit(video=args.video, aroll=args.aroll, timeline=timeline, srt=args.srt,
                              vo=args.vo, vo_timeline=args.vo_timeline, bgm=args.bgm,
                              sfx_events=args.sfx_events, sfx_stem=args.sfx_stem, badge=badge,
                              aspect=args.aspect, duration=args.duration, hide_subtitles=args.video_has_subtitles,
                              hold_path=Path(temp) / "片尾定格.png", font_path=args.font)
            export_project(edit, args.output_dir, args.name, args.install_to_jianying, args.draft_root)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError, ImportError, StopIteration) as exc:
        parser.exit(1, f"错误　{exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
