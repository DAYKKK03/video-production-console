"""按音量检测口播停顿。keep_segments 是源时间轴上以秒计的 [start, end) 对。"""

import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


_AUDIO_CODECS = {".wav": "pcm_s16le", ".mp3": "libmp3lame", ".m4a": "aac"}
_VIDEO_FORMATS = {".mp4", ".mov"}
_EVENTS = re.compile(r"\bsilence_(start|end):\s*([-+\d.eE]+)")


def _run(args):
    result = subprocess.run(args, capture_output=True, text=True, errors="replace")
    if result.returncode:
        raise RuntimeError(f"{args[0]} 执行失败：{result.stderr.strip()[-2000:]}")
    return result


def _probe(path):
    return json.loads(_run([
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path,
    ]).stdout)


def _timeline_audio(duration):
    # Match the container clock, including any delay before/after the audio stream.
    return f"aresample=async=1:first_pts=0,apad,atrim=duration={duration:.9f}"


def _detect(path, noise_db, min_silence_sec):
    if not path.is_file():
        raise FileNotFoundError(path)
    if not math.isfinite(noise_db) or not math.isfinite(min_silence_sec) or min_silence_sec <= 0:
        raise ValueError("音量阈值须为有限数值，最短静音时长须为正数")
    info = _probe(path)
    duration = float(info["format"].get("duration", 0))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("媒体时长无效")
    if not any(s["codec_type"] == "audio" for s in info["streams"]):
        raise ValueError("素材中没有音轨")
    detect = f"silencedetect=noise={noise_db}dB:d={min_silence_sec:.9f}"
    log = _run([
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info",
        "-copyts", "-start_at_zero", "-i", path, "-map", "0:a:0",
        "-af", f"{_timeline_audio(duration)},{detect}", "-f", "null", "-",
    ]).stderr
    silences = []
    start = None
    for kind, value in _EVENTS.findall(log):
        time = min(duration, max(0.0, float(value)))
        if kind == "start":
            start = time
        elif start is not None:
            if time > start:
                silences.append((start, time))
            start = None
    if start is not None and start < duration:
        silences.append((start, duration))
    # silencedetect logs rounded timestamps; snap the last boundary to EOF.
    if silences and duration - silences[-1][1] < 0.00001:
        silences[-1] = (silences[-1][0], duration)
    return info, duration, silences


def _keep(duration, silences, margin, cap):
    """Remove only the middle of a pause. Overlapping margins keep it whole."""
    segments = []
    cursor = 0.0
    for start, end in silences:
        sides = int(start > 0) + int(end < duration)
        padding = min(margin, cap / sides) if sides else 0.0
        cut_start = start + (padding if start > 0 else 0.0)
        cut_end = end - (padding if end < duration else 0.0)
        if cut_start >= cut_end:
            continue
        if cut_start > cursor:
            segments.append([cursor, cut_start])
        cursor = cut_end
    if cursor < duration:
        segments.append([cursor, duration])
    return segments


def _stats(original, trimmed):
    saved = max(0.0, original - trimmed)
    return dict(original_duration=original, trimmed_duration=trimmed,
                saved_seconds=saved, saved_percent=100 * saved / original)


def analyze_silences(media_path, noise_db=-32.0, min_silence_sec=0.35):
    """Preview cuts with 0.12 s margins per speech edge, before export limits."""
    _, duration, silences = _detect(Path(media_path).resolve(), noise_db, min_silence_sec)
    segments = _keep(duration, silences, 0.12, math.inf)
    return dict(_stats(duration, sum(b - a for a, b in segments)),
                silence_count=len(silences), keep_segments=segments)


def _split(graph, source, filters, prefix, count, video=False):
    labels = "".join(f"[{prefix}{i}]" for i in range(count))
    if count > 1:
        filters += f",{'split' if video else 'asplit'}={count}"
    graph.append(f"{source}{filters}{labels}")


def _render(source, target, info, duration, segments, scratch):
    count = len(segments)
    graph = []
    _split(graph, "[0:a:0]", _timeline_audio(duration), "as", count)
    video = None
    if target.suffix.lower() in _VIDEO_FORMATS:
        video = next((s for s in info["streams"] if s["codec_type"] == "video"
                      and not s.get("disposition", {}).get("attached_pic")), None)
    if video:
        offset = max(0.0, float(video.get("start_time", 0)) -
                     float(info["format"].get("start_time", 0)))
        normalize = (f"setpts=PTS-STARTPTS,tpad=start_mode=clone:start_duration={offset:.9f}"
                     f":stop_mode=clone:stop_duration={duration:.9f},trim=duration={duration:.9f}")
        _split(graph, f"[0:{video['index']}]", normalize, "vs", count, video=True)

    for i, (start, end) in enumerate(segments):
        bounds = f"start={start:.9f}:end={end:.9f}"
        graph.append(f"[as{i}]atrim={bounds},asetpts=PTS-STARTPTS[a{i}]")
        if video:
            graph.append(f"[vs{i}]trim={bounds},setpts=PTS-STARTPTS[v{i}]")

    audio = "[a0]"
    if video:
        inputs = "".join(f"[v{i}][a{i}]" for i in range(count))
        graph.append(f"{inputs}concat=n={count}:v=1:a=1[vout][aout]")
        audio = "[aout]"
    else:
        for i in range(1, count):
            # At most half of either neighbour may participate in this join.
            left = segments[i - 1]
            right = segments[i]
            fade = min(0.008, (left[1] - left[0]) / 2, (right[1] - right[0]) / 2)
            graph.append(f"{audio}[a{i}]acrossfade=d={fade:.9f}[join{i}]")
            audio = f"[join{i}]"

    script = scratch / "filters.txt"
    script.write_text(";\n".join(graph), encoding="utf-8")
    args = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-copyts", "-start_at_zero",
            "-i", source, "-filter_complex_script", script]
    if video:
        args += ["-map", "[vout]", "-c:v", "libx264", "-crf", "18"]
    codec = _AUDIO_CODECS.get(target.suffix.lower(), "aac")
    args += ["-map", audio, "-c:a", codec]
    if codec == "aac":
        args += ["-b:a", "192k"]
    _run(args + [target])


def _publish(rendered, output, sidecar, report_path):
    # Serialize just the two renames across local exporters; rendering stays parallel.
    directory = os.open(output.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        previous = sidecar.with_name("previous-report")
        if report_path.is_file() or report_path.is_symlink():
            shutil.copy2(report_path, previous, follow_symlinks=False)
        os.replace(sidecar, report_path)
        try:
            os.replace(rendered, output)
        except OSError:
            if os.path.lexists(previous):
                os.replace(previous, report_path)
            else:
                report_path.unlink()
            raise
    finally:
        os.close(directory)


def auto_trim_media(input_path, output_path, noise_db=-32.0, min_silence_sec=0.35,
                    margin_sec=0.12, max_keep_silence=0.18):
    """Export first audio + first picture track. Audio extensions export audio alone.

    A cut below 0.2 s is skipped. Matching extensions then use a byte copy;
    a requested format conversion still encodes. Entirely silent clips with
    no usable segments raise ValueError. The sidecar is <output>.report.json.
    speedup_ratio is original duration divided by measured output duration.
    """
    source = Path(input_path).resolve()
    output = Path(output_path).absolute()
    suffix = output.suffix.lower()
    if suffix not in _AUDIO_CODECS and suffix not in _VIDEO_FORMATS:
        raise ValueError(f"不支持的输出格式：{suffix}")
    if not all(math.isfinite(x) and x >= 0 for x in (margin_sec, max_keep_silence)):
        raise ValueError("缓冲时长和保留静音上限须为非负有限数值")
    if output.exists() and source.exists() and output.samefile(source):
        raise ValueError("输出路径不能覆盖原素材")
    info, duration, silences = _detect(source, noise_db, min_silence_sec)
    segments = _keep(duration, silences, margin_sec, max_keep_silence)
    changed = duration - sum(b - a for a, b in segments) >= 0.2 - 1e-9
    if not changed:
        segments = [[0.0, duration]]
    if not segments:
        raise ValueError("整段素材均为静音，没有可导出的语音")

    report_path = output.with_name(output.name + ".report.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.is_dir() or report_path.is_dir():
        raise IsADirectoryError("输出媒体或报告路径指向目录")
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        scratch = Path(directory)
        rendered = scratch / ("media" + suffix)
        if not changed and suffix == source.suffix.lower():
            shutil.copyfile(source, rendered)
            trimmed = duration
        else:
            _render(source, rendered, info, duration, segments, scratch)
            trimmed = float(_probe(rendered)["format"]["duration"])
        report = dict(_stats(duration, trimmed), silence_count=len(silences),
                      keep_segments=segments, changed=changed, speedup_ratio=duration / trimmed,
                      output_path=str(output), report_path=str(report_path))
        sidecar = scratch / "report.json"
        sidecar.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
        _publish(rendered, output, sidecar, report_path)
    return report
