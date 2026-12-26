#!/usr/bin/env python3
"""Storyboard, voice alignment, renderer timeline, and reference-based SDR grade."""

from __future__ import annotations

import argparse
from array import array
from bisect import bisect_right
from difflib import SequenceMatcher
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
import unicodedata
import wave

ASSETS = Path(__file__).resolve().parents[2] / "可复用资产库"
MINIMAX_SCRIPT = ASSETS / "脚本模板" / "minimax_voice.py"
SCRIPT_COLUMNS = ("序号", "口播台词", "镜头模式", "画风或画面描述", "重点词", "音效提示")
MODES = {"动画", "真人", "画中画"}
VOICE_FORMATS = {".mp4", ".mov", ".m4a", ".mp3", ".wav"}
OPENING_SECONDS = 30
SAMPLE_RATE = 16000
FRAME_SECONDS = 0.02


def _run(args, **kwargs):
    result = subprocess.run([str(arg) for arg in args], capture_output=True, **kwargs)
    if result.returncode:
        error = result.stderr
        if isinstance(error, bytes):
            error = error.decode("utf-8", "replace")
        raise RuntimeError(f"{args[0]}: {error.strip()}")
    return result


def _markdown_cells(line):
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith(r"\|"):
        line = line[:-1]
    cells = re.split(r"(?<!\\)\|", line)
    return [re.sub(r"<br\s*/?>", " ", s.replace(r"\|", "|"), flags=re.I).strip()
            for s in cells]


def _blank(text):
    return "" if text in {"-", "—", "无", "暂无", "None"} else text


def _speech_weight(char):
    if char.isspace():
        return 0.0
    return 0.0 if unicodedata.category(char).startswith("P") else 1.0


def _speech_count(text):
    return sum(_speech_weight(char) for char in text)


def _keywords(text):
    parts = re.split(r"[、，,；;｜|/]+", _blank(text))
    return list(dict.fromkeys(part.strip(" *`\t") for part in parts if part.strip(" *`\t")))


def _opening_count(ends):
    return max(1, bisect_right(ends, OPENING_SECONDS + 0.000001)) if ends else 0


def parse_storyboard(script_path, *, first_30s=False, chars_per_second=4.8):
    """Return shot dictionaries in table order. Preview filtering estimates complete rows."""
    if not math.isfinite(chars_per_second) or chars_per_second <= 0:
        raise ValueError("chars_per_second must be positive")
    rows = []
    column_order = None
    found_header = False
    for number, line in enumerate(Path(script_path).read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip() or "|" not in line:
            if column_order is not None and rows:
                break
            continue
        cells = _markdown_cells(line)
        if all(name in cells for name in SCRIPT_COLUMNS):
            column_order = [cells.index(name) for name in SCRIPT_COLUMNS]
            found_header = True
            continue
        if column_order is None:
            continue
        if all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells):
            continue
        if len(cells) <= max(column_order):
            raise ValueError(f"第 {number} 行分镜列数不足")
        shot, text, mode, visual, keywords, sfx = (cells[i] for i in column_order)
        mode = _blank(mode.strip(" *`")) or "动画"
        if mode not in MODES:
            raise ValueError(f"第 {number} 行镜头模式无效：{mode}")
        id_text = shot.strip(" *`").rstrip(".、")
        shot_id = int(id_text) if re.fullmatch(r"[0-9]+", id_text) else id_text
        if not id_text or any(row["id"] == shot_id for row in rows):
            raise ValueError(f"第 {number} 行分镜序号为空或重复：{shot}")
        text = " ".join(_blank(text).split())
        rows.append({
            "id": shot_id, "text": text, "mode": mode, "visual": _blank(visual),
            "keywords": _keywords(keywords), "sfx_hint": _blank(sfx),
            "estimated_duration": round(max(1.0, _speech_count(text) / chars_per_second + 0.18), 6),
        })
    if not rows:
        if found_header:
            raise ValueError("分镜表没有数据行")
        raise ValueError(f"找不到分镜表表头：{' | '.join(SCRIPT_COLUMNS)}")
    if first_30s:
        ends = []
        for row in rows:
            ends.append((ends[-1] if ends else 0) + row["estimated_duration"])
        return rows[:_opening_count(ends)]
    return rows


# Alignment is stdlib-only with FFmpeg. Optional recognition supplies text anchors.
def _decode_and_measure(path):
    result = _run([
        "ffmpeg", "-hide_banner", "-loglevel", "info", "-nostdin", "-i", path,
        "-map", "0:a:0", "-af",
        f"aresample={SAMPLE_RATE}:out_chlayout=mono:first_pts=0,silencedetect=noise=-38dB:d=0.13",
        "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
    ])
    pcm = array("h")
    pcm.frombytes(result.stdout)
    if sys.byteorder != "little":
        pcm.byteswap()
    duration = len(pcm) / SAMPLE_RATE
    if not duration:
        raise ValueError(f"录音为空：{path}")

    frame_size = round(SAMPLE_RATE * FRAME_SECONDS)
    levels = []
    for start in range(0, len(pcm), frame_size):
        frame = pcm[start:start + frame_size]
        rms = math.sqrt(sum(sample * sample for sample in frame) / len(frame))
        levels.append(20 * math.log10(max(rms / 32768, 1e-7)))

    ordered = sorted(levels)
    floor = ordered[int((len(ordered) - 1) * 0.2)]
    peak = ordered[int((len(ordered) - 1) * 0.9)]
    if peak < -85:
        peak = max(levels)
    gate = max(-82, min(peak - 10, max(peak - 31, floor + 7)))

    pauses = []
    start = None
    for kind, time in re.findall(rb"silence_(start|end):\s*(-?[\d.]+)", result.stderr):
        time = min(duration, max(0.0, float(time)))
        if kind == b"start":
            start = time
        elif start is not None:
            pauses.append((start, time))
            start = None
    if start is not None:
        pauses.append((start, duration))

    active = [level >= gate for level in levels]
    # Do not treat consistently quiet speech as silence just because it sits below -38 dBFS.
    if peak >= -35:
        for start, end in pauses:
            for index in range(math.ceil(start / FRAME_SECONDS),
                               min(len(levels), math.floor(end / FRAME_SECONDS))):
                active[index] = False
    if not any(active):
        raise ValueError(f"录音没有可检测的声音：{path}")
    return duration, levels, active


def _runs(flags, value):
    start = None
    for index, flag in enumerate([*flags, not value]):
        if flag == value and start is None:
            start = index
        elif flag != value and start is not None:
            yield start, index
            start = None


def _best_boundaries(rows, levels, active):
    weights = [_speech_count(row["text"]) for row in rows]
    prefix = [0]
    for flag in active:
        prefix.append(prefix[-1] + int(flag))
    frames = len(active)
    if frames < len(rows):
        raise ValueError("录音太短，无法为全部分镜分配时间")
    quiet_runs = [(left, right) for left, right in _runs(active, False) if right - left >= 4]
    pauses = {round((left + right) / 2): min(1, (right - left) / 12)
              for left, right in quiet_runs if left > 0 and right < frames}
    quiet_starts = {left: min(1, (right - left) / 12) for left, right in quiet_runs}
    quiet_ends = {right: min(1, (right - left) / 12) for left, right in quiet_runs}

    total_weight = sum(weights) or 1.0
    points = {0: (0.0, None)}
    layers = [points]
    cumulative = 0.0
    for i, weight in enumerate(weights):
        cumulative += weight
        expected_end = prefix[-1] * cumulative / total_weight
        expected_length = prefix[-1] * weight / total_weight
        center = min(frames, bisect_right(prefix, expected_end) - 1)
        minimum, maximum = i + 1, frames - (len(rows) - i - 1)
        preferred_pauses = pauses
        if i == len(rows) - 1:
            candidates = {frames}
        else:
            if weight > 0 and weights[i + 1] == 0:
                preferred_pauses = quiet_starts
            elif weight == 0 and weights[i + 1] > 0:
                preferred_pauses = quiet_ends
            radius = max(12, round(frames / len(rows) * 0.75))
            local = range(max(minimum, center - radius), min(maximum, center + radius) + 1)
            troughs = sorted(local, key=lambda frame: (
                levels[min(frame, frames - 1)] + 12 * abs(frame - center) / radius
            ))[:16]
            nearby_pauses = sorted(preferred_pauses, key=lambda frame: abs(prefix[frame] - expected_end))[:42]
            candidates = {min(maximum, max(minimum, center)), minimum, maximum, *troughs}
            candidates.update(frame for frame in nearby_pauses if minimum <= frame <= maximum)
        next_points = {}
        for frame in candidates:
            drift = abs(prefix[frame] - expected_end) / max(12.0, prefix[-1] / len(rows))
            penalty = (0.20 * drift ** 2 - 1.25 * preferred_pauses.get(frame, 0.0)) if frame < frames else 0
            options = []
            for previous, (cost, _) in points.items():
                if previous >= frame:
                    continue
                spoken = prefix[frame] - prefix[previous]
                if weight > 0:
                    ratio = (spoken + 3) / (expected_length + 3)
                    mismatch = 2.1 * math.log(ratio) ** 2 + (4.0 if not spoken else 0.0)
                else:
                    mismatch = spoken * 0.25 + 0.5 / (frame - previous)
                options.append((cost + mismatch + penalty, previous))
            if options:
                next_points[frame] = min(options)
        points = next_points
        layers.append(points)

    boundaries = [frames]
    for layer in reversed(layers[1:]):
        boundaries.append(layer[boundaries[-1]][1])
    return list(reversed(boundaries))


def _char_times(text, voiced_ranges):
    """Distribute spoken characters across voiced time, skipping measured pauses."""
    totals = [0.0]
    for start, end in voiced_ranges:
        totals.append(totals[-1] + end - start)
    weight_sum = max(1, _speech_count(text))

    def locate(position, ending):
        if position >= totals[-1] - 1e-9:
            return voiced_ranges[-1][1]
        segment = max(0, bisect_right(totals, position + 1e-9) - 1)
        if ending and segment and abs(totals[segment] - position) < 1e-8:
            return voiced_ranges[segment - 1][1]
        return voiced_ranges[segment][0] + max(0, position - totals[segment])

    elapsed = 0.0
    times = []
    for char in text:
        weight = _speech_weight(char)
        if weight:
            start = locate(elapsed, False)
            elapsed += weight / weight_sum * totals[-1]
            times.append((start, locate(elapsed, True)))
        else:
            point = locate(elapsed, True)
            times.append((point, point))
    return times


def _energy_alignment(rows, duration, levels, active):
    frames = _best_boundaries(rows, levels, active)
    result = []
    for left, right, row in zip(frames, frames[1:], rows):
        start, end = left * FRAME_SECONDS, min(duration, right * FRAME_SECONDS)
        voiced = [(start + a * FRAME_SECONDS, min(end, start + b * FRAME_SECONDS))
                  for a, b in _runs(active[left:right], True)] if row["text"] else []
        ranges = voiced or [(start, end)]
        result.append((ranges[0][0], ranges[-1][1], _char_times(row["text"], ranges)))
    return result


def _word_entries(segments, *, mappings):
    entries = []
    for segment in segments:
        words = segment.get("words") if mappings else segment.words
        for word in words or []:
            entry = (word["word"], word["start"], word["end"]) if mappings else (
                word.word, word.start, word.end)
            if entry[2] > entry[1]:
                entries.append(entry)
    return entries


def _recognize(path, model, language):
    """Try installed Whisper backends and cached models only."""
    cli = shutil.which("whisper-cli")
    model_dir = Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache")
    ggml = os.getenv("WHISPER_CPP_MODEL")
    cli_model = Path(ggml) if ggml else model_dir / "whisper" / f"ggml-{model}.bin"

    def from_cli():
        if not (cli and cli_model.is_file()):
            return []
        with tempfile.TemporaryDirectory(prefix="dashi-whisper-") as tmp:
            audio = Path(tmp) / "vo.wav"
            output = Path(tmp) / "transcript"
            _run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn",
                  "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", audio])
            _run([cli, "-m", cli_model, "-f", audio, "-l", language or "auto",
                  "-oj", "-of", output, "-ml", "1", "-sow"], timeout=600)
            data = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))
            return [(item["text"], item["offsets"]["from"] / 1000, item["offsets"]["to"] / 1000)
                    for item in data["transcription"]]

    def from_faster():
        if not importlib.util.find_spec("faster_whisper"):
            return []
        from faster_whisper import WhisperModel
        engine = WhisperModel(model, device="cpu", compute_type="int8", local_files_only=True)
        segments, _ = engine.transcribe(str(path), language=language, word_timestamps=True)
        return _word_entries(segments, mappings=False)

    def from_python():
        checkpoint = model_dir / "whisper" / f"{model}.pt"
        if not checkpoint.is_file() or not importlib.util.find_spec("whisper"):
            return []
        import whisper
        engine = whisper.load_model(str(checkpoint), device="cpu")
        result = engine.transcribe(str(path), language=language, word_timestamps=True, fp16=False)
        return _word_entries(result["segments"], mappings=True)

    for recognize in (from_cli, from_faster, from_python):
        try:
            words = recognize()
            if words:
                return words
        except Exception:
            # Missing model, incompatible runtime or failed transcription: the energy
            # alignment remains available without importing any recognition dependency.
            continue
    return []


def _normalized_chars(text):
    for index, char in enumerate(text):
        if _speech_weight(char):
            for normalized in unicodedata.normalize("NFKC", char).casefold():
                yield index, normalized


def _with_recognition(rows, words, duration, baseline):
    """Use monotone transcript matches as anchors and interpolate unmatched characters."""
    script = [(row_index, index, char) for row_index, row in enumerate(rows)
              for index, char in _normalized_chars(row["text"])]
    transcript = []
    for text, start, end in words:
        start, end = max(0, start), min(duration, end)
        if end <= start:
            continue
        timing = _char_times(text, [(start, end)])
        transcript.extend((char, timing[index]) for index, char in _normalized_chars(text))
    if not script or not transcript:
        return baseline, False
    matcher = SequenceMatcher(None, "".join(item[2] for item in script),
                              "".join(item[0] for item in transcript), autojunk=False)
    anchors = [{} for _ in rows]
    matches = 0
    for block in matcher.get_matching_blocks():
        matches += block.size
        for i in range(block.size):
            row, char, _ = script[block.a + i]
            begin, end = transcript[block.b + i][1]
            previous = anchors[row].get(char, (begin, end))
            anchors[row][char] = (min(previous[0], begin), max(previous[1], end))
    if matches / len(script) < 0.62:
        return baseline, False

    starts, ends = [], []
    for row, points, (fallback_start, fallback_end, _) in zip(rows, anchors, baseline):
        spoken = [i for i, char in enumerate(row["text"]) if _speech_weight(char)]
        if not points or len(points) / len(spoken) < 0.50:
            points.clear()
            starts.append(fallback_start)
            ends.append(fallback_end)
            continue
        first, last = min(points), max(points)
        nominal = (fallback_end - fallback_start) / max(1, len(spoken))
        starts.append(max(0, points[first][0] - nominal * bisect_right(spoken, first - 1)))
        ends.append(min(duration, points[last][1] + nominal * (len(spoken) - bisect_right(spoken, last))))

    boundaries = [0.0]
    for i in range(1, len(rows)):
        midpoint = (ends[i - 1] + starts[i]) / 2
        boundary = max(boundaries[-1], min(duration, midpoint))
        boundaries.append(boundary)
    boundaries.append(duration)
    if any(b - a < 0.001 for a, b in zip(boundaries, boundaries[1:])):
        return baseline, False

    result = []
    for i, row in enumerate(rows):
        lo, hi = boundaries[i:i + 2]
        start, end = max(lo, starts[i]), min(hi, ends[i])
        if end <= start:
            return baseline, False
        if not anchors[i] and start == baseline[i][0] and end == baseline[i][1]:
            result.append(baseline[i])
            continue
        times = []
        previous_index = 0
        previous_end = start
        for index, (begin, stop) in sorted(anchors[i].items()):
            begin = min(end, max(previous_end, begin))
            stop = min(end, max(begin, stop))
            times.extend(_char_times(row["text"][previous_index:index], [(previous_end, begin)]))
            times.append((begin, stop))
            previous_index, previous_end = index + 1, stop
        times.extend(_char_times(row["text"][previous_index:], [(previous_end, end)]))
        result.append((start, end, times))
    return result, any(anchors)


def _find_wav_segments(project_dir, rows):
    searched = [project_dir / "vo_lines" / "clean", project_dir / "vo_lines",
                project_dir / "音频后期" / "vo_lines" / "clean",
                project_dir / "分句配音", project_dir]
    for folder in searched:
        by_index = {}
        for candidate in sorted(folder.glob("*.wav")):
            match = re.fullmatch(r"(?:(?:line|vo|分句)[ _-]*)?0*([1-9][0-9]*)",
                                 candidate.stem, flags=re.I)
            if match:
                by_index.setdefault(int(match[1]), candidate)
        row_ids = [row["id"] for row in rows]
        if all(shot_id in by_index for shot_id in row_ids):
            return [by_index[shot_id] for shot_id in row_ids]
        if all(i in by_index for i in range(1, len(rows) + 1)):
            return [by_index[i] for i in range(1, len(rows) + 1)]
    return None


def _build_voiceover(rows, project_dir, segments, voice_id, first_30s):
    """Assemble measured per-line audio using the existing MiniMax synthesis interface."""
    segments = [Path(path) for path in segments] if segments is not None else _find_wav_segments(project_dir, rows)
    if segments is not None and len(segments) != len(rows):
        raise ValueError(f"分句音频数量 {len(segments)} 与分镜行数 {len(rows)} 不一致")
    if segments is None:
        if not voice_id:
            raise ValueError("请提供完整口播、分句 WAV，或指定 MiniMax --minimax-voice-id")
        minimax = runpy.run_path(str(MINIMAX_SCRIPT))
        api_key = minimax["load_api_key"]()

    method = "segments" if segments is not None else "minimax"
    output = project_dir / "口播.wav"
    timing = []
    frame_position = 0
    with tempfile.TemporaryDirectory(prefix=".voiceover-", dir=project_dir) as tmp:
        tmp = Path(tmp)
        assembled = tmp / output.name
        with wave.open(str(assembled), "wb") as audio:
            audio.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            for i, row in enumerate(rows):
                if segments is None and not row["text"]:
                    pcm = bytes(round(row["estimated_duration"] * 48000) * 2)
                else:
                    source = segments[i] if segments is not None else tmp / f"line_{i+1}.mp3"
                    if segments is None:
                        minimax["synth_line"](row["text"], source, voice_id, api_key)
                    pcm = _run(["ffmpeg", "-v", "error", "-nostdin", "-i", source, "-map", "0:a:0",
                                "-ar", "48000", "-ac", "1", "-f", "s16le", "pipe:1"]).stdout
                frames = len(pcm) // 2
                if not frames:
                    raise ValueError(f"第 {i + 1} 句音频为空")
                original_end = (frame_position + frames) / 48000
                if first_30s and frame_position + frames > OPENING_SECONDS * 48000:
                    if timing:
                        break
                    frames = OPENING_SECONDS * 48000
                    pcm = pcm[:frames * 2]
                start, end = frame_position / 48000, (frame_position + frames) / 48000
                times = _char_times(row["text"], [(start, original_end)])
                timing.append((start, end, [(min(a, end), min(b, end)) for a, b in times]))
                audio.writeframes(pcm)
                frame_position += frames
                if first_30s and frame_position >= OPENING_SECONDS * 48000:
                    break
        assembled.replace(output)
    return output, frame_position / 48000, timing, method


def _caption_ranges(text, max_length=15):
    start = 0
    while start < len(text):
        while start < len(text) and text[start].isspace():
            start += 1
        if start == len(text):
            break
        end = min(start + max_length, len(text))
        if end < len(text):
            punctuation = [i for i in range(start + 3, end) if text[i] in "。！？；，、：,.!?;:"]
            spaces = [i for i in range(start + 3, end + 1) if text[i].isspace()]
            if punctuation:
                end = punctuation[-1] + 1
            elif spaces:
                end = spaces[-1]
            elif end - start > 1 and text[end] in "。！？；，、：,.!?;:）》】」’”":
                # Move a character together with its punctuation to the next cue.
                end -= 1
        trimmed_end = end
        while trimmed_end > start and text[trimmed_end - 1].isspace():
            trimmed_end -= 1
        if trimmed_end > start:
            yield start, trimmed_end
        start = end


def _mark_spans(text, keyword, times):
    positions = list(_normalized_chars(text))
    compact = "".join(char for _, char in positions)
    target = "".join(char for _, char in _normalized_chars(keyword))
    if not target:
        return []
    result = []
    for match in re.finditer(re.escape(target), compact):
        left = positions[match.start()][0]
        right = positions[match.end() - 1][0]
        if times[right][1] > times[left][0]:
            result.append([round(times[left][0], 6), round(times[right][1], 6)])
    return result


def _srt_stamp(seconds):
    ms = round(seconds * 1000)
    hours, ms = divmod(ms, 3600000)
    minutes, ms = divmod(ms, 60000)
    seconds, ms = divmod(ms, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{ms:03}"


def _opening_preview(rows, timing, duration):
    shot_ends = [(timing[i][1] + timing[i + 1][0]) / 2 for i in range(len(timing) - 1)]
    shot_ends.append(duration)
    count = _opening_count(shot_ends)
    duration = min(OPENING_SECONDS, shot_ends[count - 1])
    if timing[count - 1][1] > duration:
        start, end, times = timing[count - 1]
        timing[count - 1] = (min(start, duration), min(end, duration), [
            (min(a, duration), min(b, duration)) for a, b in times
        ])
    return rows[:count], timing[:count], duration


def _write_alignment(project_dir, title, rows, timing, duration, audio, method, first_30s):
    shots, cues, marks = [], [], {}
    emphasis = list(dict.fromkeys(word for row in rows for word in row["keywords"]))
    entries = []
    for index, (row, (start, end, times)) in enumerate(zip(rows, timing)):
        shot_start = shots[-1]["end"] if shots else 0.0
        shot_end = (end + timing[index + 1][0]) / 2 if index + 1 < len(rows) else duration
        shot = {"id": row["id"], "start": shot_start, "end": round(shot_end, 6),
                "title": row["visual"] or row["text"][:15], "en": ""}
        shots.append(shot)
        local_marks = {}
        for keyword in row["keywords"]:
            spans = _mark_spans(row["text"], keyword, times)
            if spans:
                marks.setdefault(keyword, spans[0])
                local_marks[keyword] = spans
        entries.append({
            **row, **shot, "voice_start": round(start, 6), "voice_end": round(end, 6),
            "marks": local_marks,
            "characters": [{"text": char, "start": round(a, 6), "end": round(b, 6)}
                           for char, (a, b) in zip(row["text"], times)],
        })
        caption_text = row["text"]
        if first_30s and times and times[-1][0] == duration:
            visible = next((i for i, (a, _) in enumerate(times) if a >= duration), len(times))
            caption_text = caption_text[:visible]
        for a, b in _caption_ranges(caption_text):
            spoken = [(left, right) for left, right in times[a:b] if right > left]
            if not spoken:
                continue
            begin, stop = spoken[0][0], spoken[-1][1]
            if _srt_stamp(stop) == _srt_stamp(begin):
                continue
            cues.append({"id": len(cues) + 1, "line_id": row["id"], "text": row["text"][a:b],
                         "show": round(begin, 6), "start": round(begin, 6), "end": round(stop, 6),
                         "hide": round(min(shot_end, stop + 0.12), 6)})
    for cue, next_cue in zip(cues, cues[1:]):
        cue["hide"] = min(cue["hide"], next_cue["show"])

    highlights = [{"text": keyword, "role": role}
                  for keyword, role in zip((word for word in emphasis if word in marks), ("A", "B"))]
    timeline = {"title": title, "duration": round(duration, 6), "highlights": highlights,
                "emphasis": emphasis, "shots": shots, "cues": cues, "marks": marks}
    manifest = {**timeline, "shots": entries, "voiceover": str(audio.resolve()),
                "alignment": method, "first_30s": first_30s,
                "timeline": "timeline.js", "subtitles": "字幕.srt"}
    js = (
        "window.TL = " + json.dumps(timeline, ensure_ascii=False, indent=2) + ";\n"
        "window.TL.has = (k) => Object.prototype.hasOwnProperty.call(window.TL.marks, k);\n"
        "window.TL.mark = (k) => window.TL.has(k) ? window.TL.marks[k][0] : 0;\n"
        "window.TL.markEnd = (k) => window.TL.has(k) ? window.TL.marks[k][1] : 0;\n"
        "window.TL.cueAt = (t) => window.TL.cues.find((c) => t >= c.show && t < c.hide) || null;\n"
        "window.DURATION = window.TL.duration;\n"
    )
    srt = "\n\n".join(f"{cue['id']}\n{_srt_stamp(cue['start'])} --> {_srt_stamp(cue['end'])}\n{cue['text']}"
                      for cue in cues)
    with tempfile.TemporaryDirectory(prefix=".alignment-", dir=project_dir) as directory:
        temporary = Path(directory)
        for name, content in (("字幕.srt", srt + "\n"), ("timeline.js", js),
                              ("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")):
            (temporary / name).write_text(content, encoding="utf-8")
        for name in ("字幕.srt", "timeline.js", "manifest.json"):
            (temporary / name).replace(project_dir / name)
    return manifest


def align_voiceover_to_script(voiceover_path, script_lines, project_dir=None, *,
                              title=None, first_30s=False, use_whisper=True,
                              whisper_model="base", language="zh",
                              wav_segments=None, minimax_voice_id=None):
    """Align a recording (or use None with per-line audio), write outputs, return manifest."""
    script_path = Path(script_lines) if isinstance(script_lines, (str, os.PathLike)) else None
    rows = parse_storyboard(script_path) if script_path else list(script_lines)
    if not rows:
        raise ValueError("分镜列表为空")
    project_dir = Path(project_dir) if project_dir is not None else (
        script_path.parent if script_path else Path.cwd())
    project_dir.mkdir(parents=True, exist_ok=True)
    title = title or project_dir.resolve().name
    if voiceover_path is None:
        if wav_segments is None and script_path and script_path.parent.resolve() != project_dir.resolve():
            wav_segments = _find_wav_segments(project_dir, rows) or _find_wav_segments(script_path.parent, rows)
        elif wav_segments is not None and script_path:
            wav_segments = [script_path.parent / path if not Path(path).exists() else Path(path)
                            for path in wav_segments]
        audio, duration, timing, method = _build_voiceover(
            rows, project_dir, wav_segments, minimax_voice_id, first_30s)
        rows = rows[:len(timing)]
    else:
        audio = Path(voiceover_path)
        if audio.suffix.lower() not in VOICE_FORMATS:
            raise ValueError(f"不支持的口播格式：{audio.suffix}")
        duration, levels, active = _decode_and_measure(audio)
        timing = _energy_alignment(rows, duration, levels, active)
        method = "energy_dp"
        if use_whisper:
            words = _recognize(audio, whisper_model, language)
            timing, used = _with_recognition(rows, words, duration, timing)
            if used:
                method = "whisper"
        if first_30s:
            rows, timing, duration = _opening_preview(rows, timing, duration)
    return _write_alignment(project_dir, title, rows, timing, duration, audio, method, first_30s)


def _srgb_to_lab(rgb, np):
    matrix = np.array([[0.4124564, 0.3575761, 0.1804375],
                       [0.2126729, 0.7151522, 0.0721750],
                       [0.0193339, 0.1191920, 0.9503041]])
    linear = np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)
    xyz = (linear @ matrix.T) / [0.95047, 1.0, 1.08883]
    delta = 6 / 29
    x, y, z = np.moveaxis(np.where(xyz > delta ** 3, np.cbrt(xyz),
                                  xyz / (3 * delta ** 2) + 4 / 29), -1, 0)
    return np.stack((116 * y - 16, 500 * (x - y), 200 * (y - z)), axis=-1)


def _lab_to_srgb(lab, np):
    l, a, b = np.moveaxis(lab, -1, 0)
    y = (l + 16) / 116
    f = np.stack((y + a / 500, y, y - b / 200), axis=-1)
    delta = 6 / 29
    xyz = np.where(f > delta, f ** 3, 3 * delta ** 2 * (f - 4 / 29))
    matrix = np.array([[3.2404542, -1.5371385, -0.4985314],
                       [-0.9692660, 1.8760108, 0.0415560],
                       [0.0556434, -0.2040259, 1.0572252]])
    rgb = (xyz * [0.95047, 1.0, 1.08883]) @ matrix.T
    rgb = np.clip(rgb, 0, 1)
    return np.where(rgb <= 0.0031308, 12.92 * rgb, 1.055 * rgb ** (1 / 2.4) - 0.055)


def _skin_statistics(rgb, np):
    lab = _srgb_to_lab(rgb.reshape(-1, 3), np)
    l, a, b = lab.T
    hue = np.degrees(np.arctan2(b, a))
    # Select plausible warm, mid-bright skin pixels and reject neutral and vivid backgrounds.
    candidates = ((l >= 40) & (l <= 82) & (a >= 6) & (a <= 41) &
                  (b >= 3) & (b <= 61) & (hue >= 13) & (hue <= 82))
    skin = lab[candidates]
    if len(skin) < 24:
        raise ValueError("参考图或视频中缺少可用的中亮部肤色像素")
    median = np.median(skin, axis=0)
    # Discard fringe colors when the skin candidate distribution is mixed.
    distance = np.linalg.norm((skin - median) / [27, 14, 21], axis=1)
    cluster = skin[distance <= np.quantile(distance, 0.8) + 1e-6]
    l25, l75 = np.quantile(cluster[:, 0], [0.25, 0.75])
    return np.median(cluster, axis=0), float(l75 - l25), len(cluster)


def _smoothstep(low, high, values, np):
    x = np.clip((values - low) / (high - low), 0, 1)
    return x * x * (3 - 2 * x)


def _reference_lut(source, reference, size, np):
    source_skin, source_iqr, _ = source
    reference_skin, reference_iqr, _ = reference
    delta_l, delta_a, delta_b = reference_skin - source_skin
    delta_l = float(np.clip(delta_l, -8, 8))
    # Retain red in skin. A less red reference must not flatten the original complexion.
    delta_a = float(np.clip(delta_a, 0, 5))
    delta_b = float(np.clip(delta_b, -23, 0))
    contrast = float(np.clip(reference_iqr / source_iqr, 0.78, 1.24)) if min(
        source_iqr, reference_iqr
    ) >= 1.5 else 1.0
    grid = np.linspace(0, 1, size)
    b_grid, g_grid, r_grid = np.meshgrid(grid, grid, grid, indexing="ij")
    rgb = np.stack((r_grid, g_grid, b_grid), axis=-1)
    lab = _srgb_to_lab(rgb, np)
    l, a, b = np.moveaxis(lab, -1, 0)
    skin_chroma = np.exp(-0.5 * (((a - source_skin[1]) / 20) ** 2 +
                                  ((b - source_skin[2]) / 29) ** 2))
    skin_chroma *= _smoothstep(1, 8, a, np) * _smoothstep(1, 8, b, np)
    midtones = _smoothstep(23, 44, l, np) * (1 - _smoothstep(72, 82, l, np))
    # Chroma correction also rolls off across bright beige/white and blacks.
    chroma_weight = skin_chroma * _smoothstep(25, 42, l, np) * (1 - _smoothstep(77, 93, l, np))
    correction_l = np.clip(delta_l + (contrast - 1) * (l - source_skin[0]), -10, 10)
    adjusted_l = l + correction_l * skin_chroma * midtones
    adjusted_a = a + delta_a * chroma_weight
    adjusted_b = b + delta_b * chroma_weight * _smoothstep(3, 16, b, np)
    adjusted_b = np.where(b > 0, np.maximum(0, adjusted_b), b)
    corrected = np.stack((adjusted_l, adjusted_a, adjusted_b), axis=-1)
    return _lab_to_srgb(corrected, np), {
        "lightness_shift": delta_l, "lightness_contrast": contrast,
        "red_shift": delta_a, "yellow_shift": delta_b,
    }


def _video_rgb_filter(stream):
    matrix = stream.get("color_space")
    matrix = {"bt2020nc": "bt2020", "smpte170m": "smpte170m",
              "bt470bg": "bt601", "fcc": "fcc", "smpte240m": "smpte240m",
              "bt709": "bt709"}.get(matrix)
    if matrix is None and not stream.get("pix_fmt", "").startswith(("rgb", "bgr", "gbr")):
        matrix = "bt709" if stream["height"] >= 720 or stream["width"] >= 1280 else "bt601"
    matrix_arg = f"in_color_matrix={matrix}:" if matrix else ""
    transfer = stream.get("color_transfer")
    if transfer in {"smpte2084", "arib-std-b67"}:
        # HDR tone mapping needs a linear RGB working space before the SDR Lab LUT.
        filters = _run(["ffmpeg", "-hide_banner", "-filters"], text=True).stdout
        if not re.search(r"\bzscale\s+V->V\b", filters):
            raise ValueError("HDR 素材需要带 zscale 的 FFmpeg，请先转换为 SDR 或使用支持 zscale 的版本")
        input_transfer = "smpte2084" if transfer == "smpte2084" else "arib-std-b67"
        return (f"zscale=pin=2020:min=2020_ncl:tin={input_transfer}:t=linear:npl=100,"
                "format=gbrpf32le,zscale=p=709,tonemap=mobius:desat=0,"
                "zscale=t=iec61966-2-1:r=full,format=gbrp")
    return f"scale={matrix_arg}out_range=pc,format=rgb24"


def _sample_video(path, duration, rgb_filter, np):
    photos = []
    for fraction in (0.12, 0.35, 0.58, 0.82):
        frame = _run([
            "ffmpeg", "-v", "error", "-nostdin", "-ss", max(0, duration * fraction - 0.05),
            "-i", path, "-map", "0:v:0", "-frames:v", "1", "-an", "-sn",
            "-vf", f"{rgb_filter},scale=256:256:force_original_aspect_ratio=decrease,format=rgb24",
            "-c:v", "ppm", "-f", "image2pipe", "pipe:1",
        ]).stdout
        if frame:
            from io import BytesIO
            from PIL import Image
            with Image.open(BytesIO(frame)) as image:
                photos.append(np.asarray(image.convert("RGB")).reshape(-1, 3) / 255.0)
    if not photos:
        raise ValueError("视频中没有可采样的画面")
    return np.concatenate(photos)


def grade_video_by_reference(raw_video_path, ref_image_path, output_video_path, *,
                             lut_path=None, lut_size=33):
    """Write a reference-matched .cube and 1080p H.264 MP4, keeping the source aspect ratio."""
    import numpy as np
    from io import BytesIO
    from PIL import Image, ImageCms, ImageOps

    if not isinstance(lut_size, int) or not 17 <= lut_size <= 65:
        raise ValueError("lut_size 必须是 17 到 65 的整数")
    raw = Path(raw_video_path).resolve()
    reference = Path(ref_image_path).resolve()
    output = Path(output_video_path).resolve()
    lut = Path(lut_path).resolve() if lut_path is not None else output.with_suffix(".cube")
    if output.suffix.lower() != ".mp4" or lut.suffix.lower() != ".cube":
        raise ValueError("输出文件需分别使用 .mp4 和 .cube 扩展名")
    if output in (raw, reference) or lut in (raw, reference):
        raise ValueError("调色输出路径必须与输入素材不同")

    metadata = json.loads(_run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                               "-show_streams", "-show_format", "-of", "json", raw]).stdout)
    if not metadata["streams"]:
        raise ValueError(f"找不到视频轨：{raw}")
    stream = metadata["streams"][0]
    duration = float(stream.get("duration") if stream.get("duration") not in (None, "N/A")
                     else metadata["format"].get("duration", 0))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"视频时长无效：{raw}")
    rgb_filter = _video_rgb_filter(stream)
    source_stats = _skin_statistics(_sample_video(raw, duration, rgb_filter, np), np)
    with Image.open(reference) as image:
        image = ImageOps.exif_transpose(image)
        image.thumbnail((768, 768), Image.Resampling.LANCZOS)
        if image.info.get("icc_profile"):
            profile = ImageCms.ImageCmsProfile(BytesIO(image.info["icc_profile"]))
            image = ImageCms.profileToProfile(image, profile, ImageCms.createProfile("sRGB"),
                                               outputMode="RGB")
        reference_stats = _skin_statistics(np.asarray(image.convert("RGB")) / 255.0, np)
    cube, adjustments = _reference_lut(source_stats, reference_stats, lut_size, np)

    output.parent.mkdir(parents=True, exist_ok=True)
    lut.parent.mkdir(parents=True, exist_ok=True)
    resize = ("scale=w='if(gte(dar,1),2*round(540*dar),1080)'"
              ":h='if(gte(dar,1),1080,2*round(540/dar))'"
              ":out_color_matrix=bt709:in_range=pc:out_range=tv:flags=lanczos")
    with tempfile.TemporaryDirectory(prefix=".grade-", dir=output.parent) as directory:
        staging = Path(directory)
        local_lut = staging / "look.cube"
        header = f'TITLE "Reference Lab skin grade"\nLUT_3D_SIZE {lut_size}\nDOMAIN_MIN 0 0 0\nDOMAIN_MAX 1 1 1'
        np.savetxt(local_lut, cube.reshape(-1, 3), fmt="%.7f", header=header, comments="")
        temporary_output = staging / "graded.mp4"
        filters = (f"{rgb_filter},lut3d=file=look.cube:interp=tetrahedral,"
                   f"{resize},format=yuv420p,setsar=1")
        _run(["ffmpeg", "-v", "error", "-nostdin", "-i", raw, "-map", "0:v:0", "-map", "0:a?",
              "-vf", filters, "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt",
              "yuv420p", "-color_range", "tv", "-colorspace", "bt709", "-color_primaries",
              "bt709", "-color_trc", "bt709", "-c:a", "aac", "-b:a", "192k",
              "-movflags", "+faststart", temporary_output], cwd=staging)
        with tempfile.TemporaryDirectory(prefix=".lut-", dir=lut.parent) as lut_tmp:
            lut_copy = Path(lut_tmp) / "look.cube"
            shutil.copyfile(local_lut, lut_copy)
            lut_copy.replace(lut)
        temporary_output.replace(output)

    def describe(stats):
        return {"median_lab": stats[0].tolist(), "lightness_iqr": stats[1], "pixels": stats[2]}
    return {"video": str(output), "lut": str(lut), "source": describe(source_stats),
            "reference": describe(reference_stats), "adjustments": adjustments}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    parse = commands.add_parser("parse", help="读取分镜 Markdown 表格")
    parse.add_argument("script")
    parse.add_argument("--first-30s", action="store_true")
    align = commands.add_parser("align", help="生成字幕、时间轴和 manifest")
    align.add_argument("script")
    align.add_argument("--voiceover")
    align.add_argument("--project-dir")
    align.add_argument("--title")
    align.add_argument("--first-30s", action="store_true")
    align.add_argument("--no-whisper", action="store_true")
    align.add_argument("--whisper-model", default="base")
    align.add_argument("--language", default="zh")
    align.add_argument("--wav-segments", nargs="+")
    align.add_argument("--minimax-voice-id")
    grade = commands.add_parser("grade", help="用参考图调色并输出 LUT")
    grade.add_argument("raw_video")
    grade.add_argument("reference_image")
    grade.add_argument("output_video")
    grade.add_argument("--lut-path")
    args = parser.parse_args(argv)
    try:
        if args.command == "parse":
            result = parse_storyboard(args.script, first_30s=args.first_30s)
        elif args.command == "align":
            result = align_voiceover_to_script(
                args.voiceover, args.script, args.project_dir, title=args.title,
                first_30s=args.first_30s, use_whisper=not args.no_whisper,
                whisper_model=args.whisper_model, language=args.language,
                wav_segments=args.wav_segments, minimax_voice_id=args.minimax_voice_id)
        else:
            result = grade_video_by_reference(args.raw_video, args.reference_image,
                                              args.output_video, lut_path=args.lut_path)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
