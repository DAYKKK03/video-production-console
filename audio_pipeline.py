"""Connect the existing alignment, voice synthesis and mixing tools."""

import importlib.util
import json
import math
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import uuid
import wave

import director_pipeline
import settings_store


STUDIO = Path(__file__).resolve().parent / "vendor"
CORE = STUDIO / "大师流极简上手包" / "core"
BGM_DIR = STUDIO / "可复用资产库" / "音频素材库" / "BGM-CC-BY-4.0"
VOICE_SOURCES = {"uploaded", "minimax", "demo_tts", "free"}
VOICE_FORMATS = {".wav": "wav", ".mp3": "mp3", ".m4a": "mov", ".mp4": "mov", ".mov": "mov"}
BGM_SUFFIXES = settings_store.BGM_SUFFIXES
OUTPUTS = ("timeline.js", "字幕.srt", "manifest.json", "vo_stem.wav",
           "bgm_stem.wav", "sfx_stem.wav", "audio_preview.wav", "sfx_timeline.json")


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name, CORE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    # The sibling tool directory is a read-only dependency.
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


ALIGN = load_tool("align_and_grade")
MIX = load_tool("audio_bgm_sfx")


def probe_duration(path, *, audio_only=False, input_format=None):
    command = ["ffprobe", "-v", "error"]
    if input_format:
        command += ["-protocol_whitelist", "file", "-format_whitelist", input_format]
    if audio_only:
        command += ["-select_streams", "a:0"]
    result = subprocess.run(
        [*command, "-show_entries", "format=duration:stream=codec_type,duration",
         "-of", "json", str(path)], capture_output=True, check=True, timeout=15)
    metadata = json.loads(result.stdout)
    streams = metadata.get("streams", [])
    if audio_only and not any(stream.get("codec_type") == "audio" for stream in streams):
        raise ValueError("文件没有音轨。")
    values = [*(stream.get("duration") for stream in streams if audio_only),
              metadata.get("format", {}).get("duration")]
    for value in values:
        if value in (None, "N/A"):
            continue
        seconds = float(value)
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    raise ValueError("读取不到有效时长。")


def bgm_files(settings_path=None):
    root = BGM_DIR.resolve()
    bundled = (sorted(path for path in BGM_DIR.iterdir()
                      if path.suffix.lower() in BGM_SUFFIXES and path.is_file()
                      and path.resolve().parent == root) if BGM_DIR.is_dir() else [])
    custom = [Path(path) for path in settings_store.load_settings(settings_path)["custom_bgm_list"]]
    return list(dict.fromkeys([*bundled, *(path for path in custom if path.is_file())]))


def bgm_list(settings_path=None):
    catalog_path = BGM_DIR / "official-music-catalog.json"

    def normalize(name):
        return re.sub(r"[\s_-]+", "", name).casefold()

    titles = {}
    if catalog_path.is_file():
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        titles = {normalize(item["title"]): item["title"] for item in catalog}

    tracks = []
    for path in bgm_files(settings_path):
        try:
            duration = probe_duration(path, audio_only=True)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        name = titles.get(normalize(path.stem), path.stem.replace("-", " "))
        tracks.append({"name": name, "path": str(path), "duration": duration})
    return tracks


def resolve_bgm(selection, settings_path=None):
    if selection is None or selection == "":
        return None
    if not isinstance(selection, str) or "\x00" in selection:
        raise ValueError("请选择配乐库里的曲目，或设为无配乐。")
    selected = Path(selection).expanduser()
    absolute = selected.resolve() if selected.is_absolute() else None
    for path in bgm_files(settings_path):
        if selection == path.name or absolute == path.resolve():
            return str(path)
    raise ValueError("请选择配乐库里的曲目，或设为无配乐。")


def demo_segments(rows, directory):
    segments = []
    for index, row in enumerate(rows, 1):
        source = directory / "sentence.txt"
        source.write_text(row["text"], encoding="utf-8")
        if sys.platform != "darwin":
            speaker = shutil.which("espeak-ng")
            if not speaker:
                raise RuntimeError("请安装 eSpeak NG，或上传原声。")
            target = directory / f"line_{index:03}.wav"
            subprocess.run([speaker, "-v", "cmn", "-f", str(source), "-w", str(target)],
                           capture_output=True, timeout=60, check=True)
            segments.append(target)
            continue
        target = directory / f"line_{index:03}.aiff"
        for voice in (["-v", "Tingting"], []):
            target.unlink(missing_ok=True)
            result = subprocess.run(
                ["/usr/bin/say", *voice, "-f", str(source), "-o", str(target)],
                capture_output=True, timeout=60)
            if result.returncode == 0 and target.is_file() and target.stat().st_size > 128:
                break
        else:
            raise RuntimeError("macOS 无法生成试听人声，请检查系统语音。")
        segments.append(target)
    return segments


def smart_split_script(text, max_chars=18):
    if not isinstance(text, str) or any(ord(char) < 32 and char not in "\r\n\t" for char in text):
        raise ValueError("稿件须为文字。")
    if type(max_chars) is not int or not 1 <= max_chars <= 500:
        raise ValueError("每句字数须为 1–500 的整数。")
    lines = []
    for line in director_pipeline.split_spoken_text(text, max_chars):
        sfx = ("叮（消息提示音）" if re.search("消息|手机.*响|通知", line) else
               "打字" if re.search("键盘|敲字|打字", line) else
               "砰" if re.search("摔门|砸|拍桌", line) else
               "转场" if re.match("结果|没想到|谁知道", line) else "无")
        lines.append({"text": line, "emphasis": director_pipeline.spoken_emphasis(line), "sfx": sfx})
    if not lines:
        raise ValueError("请先填写有效的口播稿。")
    return {"lines": lines, "est_duration_sec": director_pipeline.estimate_speech_duration(
        "\n".join(line["text"] for line in lines))}


def _synthesize_segments(rows, directory, source, voice_id, settings_path):
    if source in ("free", "demo_tts"):
        return demo_segments(rows, directory)
    if source != "minimax":
        raise ValueError("局部重配仅支持本地试听和 MiniMax。")
    config = settings_store.load_settings(settings_path)
    key = config["minimax_api_key"]
    voice_id = voice_id or config["minimax_voice_id"]
    if not key or not voice_id:
        raise ValueError("请先配置 MiniMax 密钥和音色 ID。")
    synthesize = runpy.run_path(str(ALIGN.MINIMAX_SCRIPT))["synth_line"]
    paths = []
    try:
        for index, row in enumerate(rows):
            path = directory / f"minimax_{index}.mp3"
            synthesize(row["text"], path, voice_id, key)
            paths.append(path)
    except Exception:
        raise RuntimeError("MiniMax 配音失败，请检查密钥、连通性和音色权限。") from None
    return paths


def _convert_segment(source, target):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-protocol_whitelist", "file",
                    "-i", str(source), "-map", "0:a:0", "-ar", "48000", "-ac", "1",
                    "-c:a", "pcm_s16le", str(target)], capture_output=True, check=True, timeout=60)


def _copy_legacy_segments(take, cues, missing):
    """Recover unchanged lines from an older take or an aligned recording."""
    decoded = missing[0][1].parent.parent / "legacy_vo.wav"
    _convert_segment(take / "vo_stem.wav", decoded)
    try:
        with wave.open(str(decoded), "rb") as recording:
            rate = recording.getframerate()
            frames = recording.getnframes()
            for index, target in missing:
                start = min(frames, round(cues[index]["start"] * rate))
                end = min(frames, round(cues[index]["end"] * rate))
                if not 0 <= start < end:
                    raise ValueError("旧版口播时间轴无法切分，请先重新生成声音小样。")
                recording.setpos(start)
                with wave.open(str(target), "wb") as segment:
                    segment.setparams(recording.getparams())
                    segment.writeframes(recording.readframes(end - start))
    except (wave.Error, EOFError, KeyError, TypeError):
        raise ValueError("旧版口播格式不可用，请先重新生成声音小样。") from None


def rebuild_single_line_audio(project, project_dir, index, text=None, voice_source=None,
                              voice_id=None, *, settings_path=None):
    if type(index) is not int or not 0 <= index < len(project["lines"]):
        raise ValueError("台词行号无效。")
    if text is not None and (not isinstance(text, str) or not text.strip()):
        raise ValueError("台词须为非空文字。")
    source = voice_source or ("minimax" if project.get("voice_source") == "minimax" else "free")
    if source not in ("free", "demo_tts", "minimax"):
        raise ValueError("局部重配仅支持本地试听和 MiniMax。")
    build_id = project.get("build_id")
    directory = Path(project_dir).resolve()
    take = directory / "audio"
    if isinstance(build_id, str) and re.fullmatch(r"[a-f0-9]{32}", build_id):
        take = take / "builds" / build_id
    stem = take / "vo_stem.wav"
    if not stem.is_file() or stem.resolve() != stem:
        raise ValueError("当前声音小样不存在，请先生成声音。")
    lines = list(project["lines"])
    lines[index] = {**lines[index], "text": text.strip() if text is not None else lines[index]["text"]}
    modified = {**project, "lines": lines}
    result = _build_audio(modified, directory, project.get("voice_source"), project.get("bgm"),
                          voice_id or project.get("voice_id"), settings_path, (index, source, take))
    result["lines"] = lines
    result["line_audio_url"] = f"/media/projects/{project['id']}/audio/line_{index}.wav"
    return result


def render_audio(project, project_dir, voice_source=None, bgm=None, *, voice_id=None, settings_path=None):
    voice_source = voice_source or project.get("voice_source", "demo_tts")
    return _build_audio(project, Path(project_dir).resolve(), voice_source, bgm,
                        voice_id or project.get("voice_id"), settings_path)


def _build_audio(project, project_dir, voice_source, bgm, voice_id, settings_path, replacement=None):
    audio = project_dir / "audio"
    build_id = uuid.uuid4().hex
    take = audio / "builds" / build_id
    with tempfile.TemporaryDirectory(prefix=".audio-build-", dir=audio) as temporary:
        staging = Path(temporary)
        rows = ALIGN.parse_storyboard(project_dir / "分镜脚本表.md")
        for row, line in zip(rows, project["lines"]):
            row["text"] = line["text"]
        finished = staging / "finished"
        finished.mkdir()
        recording, segments = None, None
        if voice_source == "uploaded" and replacement is None:
            recording = audio / project["uploaded_voice"]["file"]
        else:
            segments = [finished / f"line_{index}.wav" for index in range(len(rows))]
            if replacement is None:
                synthesized = _synthesize_segments(rows, staging, voice_source, voice_id, settings_path)
                for source, target in zip(synthesized, segments):
                    _convert_segment(source, target)
            else:
                index, source, old_take = replacement
                missing = []
                for number, target in enumerate(segments):
                    if number == index:
                        continue
                    cached = old_take / target.name
                    if cached.is_file() and cached.resolve() == cached:
                        shutil.copyfile(cached, target)
                    else:
                        missing.append((number, target))
                if missing:
                    if len(project.get("cues", [])) != len(rows):
                        raise ValueError("旧版口播时间轴不可用，请先重新生成声音小样。")
                    _copy_legacy_segments(old_take, project["cues"], missing)
                synthesized = _synthesize_segments([rows[index]], staging, source, voice_id, settings_path)
                _convert_segment(synthesized[0], segments[index])
        manifest = ALIGN.align_voiceover_to_script(
            recording, rows, staging, title=project["title"], wav_segments=segments,
        )
        if voice_source == "minimax" and replacement is None:
            manifest["alignment"] = "minimax"
        events = MIX.match_and_fetch_sfx(manifest, staging, offline=True)
        mix = MIX.mix_master_audio(manifest["voiceover"], bgm, events, manifest["duration"], staging)
        for name in ("timeline.js", "字幕.srt"):
            (staging / name).replace(finished / name)
        for key in ("vo_stem", "bgm_stem", "sfx_stem", "sfx_timeline", "mix_final"):
            path = Path(mix[key])
            path.replace(finished / ("audio_preview.wav" if key == "mix_final" else path.name))
        manifest.update({"voice_source": voice_source, "bgm": bgm,
                         "voiceover": str(take / "vo_stem.wav"),
                         "audio_preview": str(take / "audio_preview.wav")})
        (finished / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # Publish all artifacts together. Stable names follow the same current take.
        take.parent.mkdir(exist_ok=True)
        for name in OUTPUTS:
            link = audio / name
            if not link.exists() and not link.is_symlink():
                link.symlink_to(Path("current") / name)
        finished.replace(take)
        temporary_link = staging / "current"
        temporary_link.symlink_to(Path("builds") / build_id, target_is_directory=True)
        os.replace(temporary_link, audio / "current")

    cues = [{"id": shot["id"], "text": shot["text"], "start": shot["voice_start"],
             "end": shot["voice_end"]} for shot in manifest["shots"]]
    return {
        "status": "audio_ready", "voice_source": voice_source, "bgm": bgm, "build_id": build_id,
        "duration": mix["duration"], "cues": cues, "alignment": manifest["alignment"],
        "preview_url": f"/media/projects/{project['id']}/audio/audio_preview.wav?v={build_id}",
        "unmatched_sfx": [event["hint"] for event in events if not event["path"]],
    }
