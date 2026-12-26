"""本地字幕与高光切片。所有媒体时间均为源素材上的秒数，区间左闭右开。"""

import math
import re
import tempfile
from bisect import bisect_left, bisect_right
from pathlib import Path

from auto_cut_pipeline import _detect, _probe, _publish, _run
from director_pipeline import SPOKEN_RATE, spoken_emphasis


# ASS colors use AABBGGRR. The secondary color is visible before a karaoke cue.
# Values: size, base, highlight, outline color, back color, bold, border, outline, shadow.
_STYLES = {
    "viral_gold": (76, "FFFFFF", "47D7FF", "00221A12", "70181008", -1, 1, 5, 2),
    "apple_clean": (66, "FFFFFF", "FFDF91", "80303030", "80000000", 0, 1, 1, 2),
    "cinema_sub": (59, "F0F1F4", "94D8ED", "650C0C0C", "650C0C0C", 0, 3, 6, 0),
}
_STYLE_FIELDS = ("Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
                 "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, "
                 "Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding")


def _timeline(project):
    cues = project.get("cues")
    if not cues:
        alignment = project.get("alignment")
        if isinstance(alignment, dict):
            cues = alignment.get("cues") or alignment.get("shots")
        elif isinstance(alignment, list):
            cues = alignment
    cues = cues or []
    lines = project.get("lines") or []
    by_line = {}
    for index, cue in enumerate(cues, 1):
        key = cue.get("line_id", cue.get("id", index))
        by_line.setdefault(str(key), []).append(cue)

    entries = []
    for index, line in enumerate(lines or cues, 1):
        if isinstance(line, str):
            line = {"text": line}
        key = str(line.get("id", index))
        group = by_line.pop(key, []) if lines else [line]
        for cue in group or [{}]:
            text = cue.get("text") or line.get("text", "")
            text = "\n".join(s.strip() for s in text.splitlines() if s.strip())
            if not text:
                continue
            words = line.get("keywords") or line.get("emphasis") or cue.get("keywords") or []
            if isinstance(words, str):
                words = re.split(r"[,，、;；|\n]+", words)
            words = [w.strip() for w in words if isinstance(w, str) and w.strip() and w.strip() in text]
            start = cue.get("voice_start", cue.get("start", cue.get("start_sec")))
            end = cue.get("voice_end", cue.get("end", cue.get("end_sec")))
            if cue and (start is None or end is None):
                raise ValueError(f"第 {index} 行缺少字幕起止时间")
            bounds = None if start is None else (round(float(start) * 1000), round(float(end) * 1000))
            entries.append((text, words or spoken_emphasis(text), bounds))
    if lines and by_line:
        raise ValueError("时间轴包含无法对应的台词 ID")

    # Fit consecutive unaligned lines in any available gap before the next anchor.
    result = []
    cursor = 0
    pending = []
    for text, words, bounds in entries + [("", [], None)]:
        if text and bounds is None:
            weight = max(1, sum(char.isalnum() for char in text))
            pending.append((text, words, weight))
            continue
        anchor = bounds[0] if bounds else None
        if bounds and (anchor < cursor or bounds[1] <= anchor):
            raise ValueError("字幕时间轴逆序、重叠或时长无效")
        if pending:
            weight_sum = sum(row[2] for row in pending)
            span = round(1000 * weight_sum / SPOKEN_RATE)
            if anchor is not None:
                span = min(span, anchor - cursor)
            if span < len(pending):
                raise ValueError("已对齐字幕之间没有足够时间容纳台词")
            origin, cumulative = cursor, 0
            for i, (value, terms, weight) in enumerate(pending, 1):
                cumulative += weight
                end = min(origin + span - (len(pending) - i),
                          max(cursor + 1, origin + round(span * cumulative / weight_sum)))
                result.append((cursor, end, value, terms))
                cursor = end
            pending.clear()
        if bounds:
            result.append((*bounds, text, words))
            cursor = bounds[1]
    return result


def _timestamp(ticks, ass=False):
    scale = 100 if ass else 1000
    seconds, fraction = divmod(ticks, scale)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if ass:
        return f"{hours}:{minutes:02}:{seconds:02}.{fraction:02}"
    return f"{hours:02}:{minutes:02}:{seconds:02},{fraction:03}"


def _karaoke(text, words, length, base, highlight):
    # Neutralize literal ASS controls before inserting our own tags.
    def literal(value):
        return (value.replace("\\", "\\\u2060").replace("{", r"\{")
                .replace("}", r"\}").replace("\n", r"\N"))

    terms = sorted(set(filter(None, words)), key=lambda w: (-len(w), w))
    if not terms:
        return literal(text)
    pattern = "|".join(map(re.escape, terms))
    parts = re.split(f"({pattern})", text)
    rendered = []
    offset = elapsed = 0
    for index, part in enumerate(parts):
        if not part:
            continue
        offset += len(part)
        until = round(length * offset / len(text))
        color = highlight if index % 2 else base
        rendered.append(r"{\k%d}{\c&H%s&}%s" % (until - elapsed, color, literal(part)))
        elapsed = until
    return "".join(rendered)


def export_project_subtitles(project, project_dir, style_preset="viral_gold"):
    """Return srt_path, ass_path, subtitle_count and duration_sec (last subtitle end)."""
    if style_preset not in _STYLES:
        raise ValueError(f"未知字幕预设：{style_preset}")
    rows = _timeline(project)
    size, base, accent, outline, back, bold, border, width, shadow = _STYLES[style_preset]
    style = (f"{style_preset},PingFang SC,{size},&H00{base},&H00{base},&H{outline},&H{back},"
             f"{bold},0,0,0,100,100,0,0,{border},{width},{shadow},2,90,90,220,1")
    ass = ["[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920",
           "ScaledBorderAndShadow: yes", "WrapStyle: 0", "", "[V4+ Styles]",
           "Format: " + _STYLE_FIELDS, "Style: " + style, "", "[Events]",
           "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    srt = []
    for index, (start, end, text, words) in enumerate(rows, 1):
        srt.append(f"{index}\n{_timestamp(start)} --> {_timestamp(end)}\n{text}\n\n")
        begin_cs = (start + 5) // 10
        end_cs = max(begin_cs + 1, (end + 5) // 10)
        styled = _karaoke(text, words, end_cs - begin_cs, base, accent)
        ass.append(f"Dialogue: 0,{_timestamp(begin_cs, True)},{_timestamp(end_cs, True)},"
                   f"{style_preset},,0,0,0,,{styled}")

    directory = Path(project_dir).resolve() / "subtitles"
    directory.mkdir(parents=True, exist_ok=True)
    srt_path, ass_path = directory / "subtitles.srt", directory / "subtitles_styled.ass"
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        plain, styled = Path(tmp) / "plain.srt", Path(tmp) / "styled.ass"
        plain.write_text("".join(srt), encoding="utf-8")
        styled.write_text("\n".join(ass) + "\n", encoding="utf-8")
        _publish(plain, srt_path, styled, ass_path)
    return dict(srt_path=str(srt_path), ass_path=str(ass_path), subtitle_count=len(rows),
                duration_sec=rows[-1][1] / 1000 if rows else 0.0)


def suggest_highlight_clips(media_path, target_min_sec=30.0, target_max_sec=50.0, noise_db=-32.0):
    """Return chronological candidates. speech_density is the fraction above the silence gate."""
    if not (math.isfinite(target_min_sec) and math.isfinite(target_max_sec)
            and 0 < target_min_sec <= target_max_sec):
        raise ValueError("切片时长范围无效")
    # Plan in integer microseconds, the precision used by ffprobe for container duration.
    unit = 1_000_000
    minimum, maximum = math.ceil(target_min_sec * unit), math.floor(target_max_sec * unit)
    if minimum > maximum:
        raise ValueError("时长范围小于可表示的时间精度")
    _, seconds, pauses = _detect(Path(media_path).resolve(), noise_db, 0.35)
    duration = round(seconds * unit)
    silences = [(round(a * unit), round(b * unit)) for a, b in pauses]
    starts = [a for a, _ in silences]
    ends = [b for _, b in silences]
    clips = []
    result = dict(duration_sec=seconds, clips=clips)
    if duration < minimum or silences == [(0, duration)]:
        return result
    start = ends[0] if starts and starts[0] == 0 else 0
    stop = starts[-1] if ends and ends[-1] == duration else duration
    if stop - start < minimum:
        start = min(start, duration - minimum)
        stop = start + minimum
    span = stop - start
    count = min((span + maximum - 1) // maximum, span // minimum)
    stop = min(stop, start + count * maximum)
    for remaining in range(count - 1, -1, -1):
        low = max(start + minimum, stop - remaining * maximum)
        high = min(start + maximum, stop - remaining * minimum)
        ideal = start + (stop - start) // (remaining + 1)
        # Prefer the midpoint of a reachable pause. Restrict choices so the tail still fits.
        candidates = (max(low, min(high, (a + b) // 2))
                      for a, b in silences[bisect_left(ends, low):bisect_right(starts, high)])
        end = min(candidates, key=lambda point: abs(point - ideal), default=ideal)
        quiet = sum(min(end, b) - max(start, a) for a, b in
                    silences[bisect_right(ends, start):bisect_left(starts, end)])
        length = end - start
        if quiet < length:
            density = (length - quiet) / length
            clips.append(dict(index=len(clips) + 1, start_sec=start / unit, end_sec=end / unit,
                              duration_sec=length / unit, speech_density=density,
                              label="连续口播" if density >= 0.85 else "含停顿段落"))
        start = end
    return result


def extract_clip(media_path, start_sec, end_sec, output_path):
    """Accurate input seek and decode from the previous keyframe; return the output path."""
    source, output = Path(media_path).resolve(strict=True), Path(output_path).absolute()
    if output.exists() and output.samefile(source):
        raise ValueError("输出路径与源素材相同")
    info = _probe(source)
    if not (0 <= start_sec < end_sec <= float(info["format"]["duration"])):
        raise ValueError("切片区间超出素材或时长无效")
    suffix = output.suffix.lower()
    args = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-ss", f"{start_sec:.9f}",
            "-i", source, "-t", f"{end_sec - start_sec:.9f}"]
    if suffix in {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus"}:
        args += ["-map", "0:a:0"]
        if suffix == ".wav":
            codec = next((s["codec_name"] for s in info["streams"] if s["codec_type"] == "audio"), "")
            if codec == "pcm_u8" or (codec.startswith("pcm_") and codec.endswith("le")):
                args += ["-c:a", codec]
    else:
        args += ["-map", "0:V:0?", "-map", "0:a:0?"]
        if suffix in {".mp4", ".mov", ".m4v"}:
            args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac"]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        encoded = Path(tmp) / ("clip" + suffix)
        _run(args + [encoded])
        if float(_probe(encoded)["format"].get("duration", 0)) <= 0:
            raise ValueError("导出片段为空")
        encoded.replace(output)
    return str(output)
