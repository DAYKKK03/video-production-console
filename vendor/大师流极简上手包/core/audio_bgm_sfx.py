#!/usr/bin/env python3
"""Fit music, resolve public-domain sound effects, and master aligned audio stems."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

SAMPLE_RATE = 48000
CROSSFADE_SAMPLES = round(1.5 * SAMPLE_RATE)
NOTCH = "equalizer=f=2600:width_type=q:width=1.1:g=-4.0"
LOUDNORM = "loudnorm=I=-15.5:TP=-1.5:LRA=7"
OPENVERSE = "https://api.openverse.org/v1/audio/"
NETWORK_TIMEOUT = 4.0
PUBLIC_LICENSES = {"cc0", "pdm"}
AUDIO_SUFFIXES = {".wav", ".ogg", ".mp3", ".flac", ".m4a", ".opus", ".aac", ".aif", ".aiff"}
KENNEY_DIR = (Path(__file__).resolve().parents[2] / "可复用资产库" / "音频素材库" /
              "SFX-CC0-Kenney")
SFX_RULES = (
    (("敲键盘", "打字", "键盘", "keyboard", "typing"),
     "keyboard typing", ("typing-ping.wav", "click_001.ogg")),
    (("盖章", "重击", "敲桌", "砰", "stamp", "impact"),
     "stamp impact", ("impactSoft_heavy_000.ogg", "impactWood_light_000.ogg")),
    (("翻页", "翻书", "纸张", "page turn", "paper"),
     "page turn", ("scroll_001.ogg", "open_001.ogg")),
    (("消息弹窗", "弹窗", "消息", "提示音", "通知", "notification", "pop"),
     "notification pop", ("confirmation_001.ogg", "task-push.wav", "select_001.ogg")),
    (("转场", "划过", "掠过", "呼啸", "刷过", "whoosh", "swipe"),
     "whoosh swipe", ("open_001.ogg", "scroll_001.ogg")),
    (("时钟", "钟表", "滴答", "秒针", "clock", "ticking"),
     "clock ticking", ("tick_001.ogg", "switch_001.ogg")),
    (("脚步", "走路", "footstep"),
     "footsteps", ("footstep_carpet_000.ogg", "footstep_carpet_001.ogg")),
    (("点击", "按钮", "鼠标", "click"),
     "mouse click", ("click_001.ogg", "select_001.ogg")),
    (("掉落", "放下", "落地", "drop"),
     "object drop", ("drop_001.ogg", "impactWood_light_000.ogg")),
)
SILENT_HINTS = {"", "-", "--", "—", "无", "无音效", "暂无", "none", "n/a"}


def _run(args):
    result = subprocess.run([str(arg) for arg in args], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"{args[0]}: {result.stderr.strip()}")
    return result


def _ffmpeg(*args):
    return _run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *args])


def _samples(seconds):
    seconds = float(seconds)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("时间必须是有限的非负秒数")
    return round(seconds * SAMPLE_RATE)


def _duration_samples(path, *, decode_missing=True):
    data = json.loads(_run([
        "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
        "stream=duration,duration_ts,sample_rate,time_base:format=duration", "-of", "json", path,
    ]).stdout)
    if not data["streams"]:
        raise ValueError(f"文件中没有音频：{path}")
    stream = data["streams"][0]
    samples = stream.get("duration_ts")
    if samples is not None and stream.get("time_base") == f"1/{SAMPLE_RATE}":
        return int(samples)
    duration = stream.get("duration")
    if duration in (None, "N/A"):
        duration = data["format"].get("duration")
    if duration not in (None, "N/A"):
        return _samples(duration)
    if not decode_missing:
        return 0
    # Some streamed containers omit duration metadata.
    with tempfile.TemporaryDirectory(prefix="dashi-audio-probe-") as tmp:
        decoded = Path(tmp) / "decoded.wav"
        _ffmpeg("-i", path, "-map", "0:a:0", "-ac", "2", "-ar", SAMPLE_RATE,
                "-c:a", "pcm_s24le", decoded)
        return _duration_samples(decoded, decode_missing=False)


def _finish_length(samples):
    return f"apad=whole_len={samples},atrim=end_sample={samples},asetpts=PTS-STARTPTS"


def _music_loop(source, target):
    overlap = min(CROSSFADE_SAMPLES, (source - 1) // 2)
    if overlap <= 0:
        return f"[0:a]aloop=loop=-1:size={source},atrim=end_sample={target}[music]"
    step = source - overlap
    # The repeatable cycle starts with one equal-power seam, followed by the
    # untouched middle of the track. aloop repeats that cycle without growing the graph.
    return (
        f"[0:a]asplit=4[intro_src][tail_src][head_src][middle_src];"
        f"[intro_src]atrim=end_sample={step},asetpts=PTS-STARTPTS[intro];"
        f"[tail_src]atrim=start_sample={step},asetpts=PTS-STARTPTS[tail];"
        f"[head_src]atrim=end_sample={overlap},asetpts=PTS-STARTPTS[head];"
        f"[middle_src]atrim=start_sample={overlap}:end_sample={step},asetpts=PTS-STARTPTS[middle];"
        f"[tail][head]acrossfade=ns={overlap}:c1=qsin:c2=qsin[seam];"
        "[seam][middle]concat=n=2:v=0:a=1,asetpts=N/SR/TB[cycle];"
        f"[cycle]aloop=loop=-1:size={step},atrim=end_sample={target - step},"
        "asetpts=N/SR/TB[repeat];"
        "[intro][repeat]concat=n=2:v=0:a=1,asetpts=N/SR/TB[music]"
    )


def fit_bgm_to_duration(bgm_path, duration_sec, output_path=None):
    """Return an exact-length stereo WAV with equal-power loop seams and dialogue EQ."""
    source = Path(bgm_path).resolve()
    target = _samples(duration_sec)
    if target <= 0:
        raise ValueError("目标片长必须大于 0")
    output = Path(output_path).resolve() if output_path is not None else (
        source.with_name(source.stem + "_fitted.wav"))
    if source == output or output.suffix.lower() != ".wav":
        raise ValueError("配乐输出需使用不同于输入文件的 .wav 路径")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".bgm-", dir=output.parent) as directory:
        directory = Path(directory)
        decoded = directory / "source.wav"
        staging = directory / "fitted.wav"
        _ffmpeg("-i", source, "-map", "0:a:0", "-ac", "2", "-ar", SAMPLE_RATE,
                "-c:a", "pcm_f32le", decoded)
        source_samples = _duration_samples(decoded)
        if source_samples <= 0:
            raise ValueError(f"配乐没有音频采样：{source}")
        if source_samples < target:
            graph = _music_loop(source_samples, target)
        else:
            graph = f"[0:a]atrim=end_sample={target}[music]"
        fade = min(CROSSFADE_SAMPLES, target)
        graph += (f";[music]{NOTCH},afade=t=out:ss={target - fade}:ns={fade}:curve=qsin,"
                  f"atrim=end_sample={target}[out]")
        _ffmpeg("-i", decoded, "-filter_complex", graph, "-map", "[out]",
                "-c:a", "pcm_f32le", staging)
        if _duration_samples(staging) != target:
            raise RuntimeError("配乐输出长度与目标采样数不一致")
        staging.replace(output)
    return output


def _sfx_terms(hint):
    folded = hint.casefold()
    for aliases, query, candidates in SFX_RULES:
        if any(alias in folded for alias in aliases):
            return query, candidates
    return hint, ("click_001.ogg", "select_001.ogg")


def _hints(raw):
    if isinstance(raw, str):
        if raw.strip().casefold() in SILENT_HINTS:
            return []
        # Slash-separated aliases such as 盖章/重击 describe one sound.
        groups = re.split(r"[、，,；;\n|｜]+", raw)
        parts = []
        for group in groups:
            if group.strip().casefold() in SILENT_HINTS:
                continue
            aliases = [piece.strip() for piece in re.split(r"[/／]", group) if piece.strip()]
            keys = {_sfx_terms(alias)[0] for alias in aliases}
            parts.extend([group.strip()] if len(keys) <= 1 else aliases)
    elif isinstance(raw, (tuple, list)):
        parts = [hint for item in raw for hint in _hints(item)]
    else:
        return []
    return [part for part in parts if part.casefold() not in SILENT_HINTS]


def _read_url(url, deadline, limit):
    if urlparse(url).scheme not in {"http", "https"}:
        raise ValueError("Openverse 返回的音效链接无效")
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise TimeoutError("Openverse 查询超时")
    req = Request(url, headers={"User-Agent": "DashiAudio/1.0 (public-domain SFX)"})
    with urlopen(req, timeout=timeout) as response:
        body = bytearray()
        while len(body) <= limit:
            if time.monotonic() >= deadline:
                raise TimeoutError("Openverse 响应超时")
            chunk = response.read1(min(64 * 1024, limit + 1 - len(body)))
            if not chunk:
                return bytes(body)
            body.extend(chunk)
    raise ValueError("Openverse 响应体过大")


def _openverse_search(query, deadline):
    params = {"q": query, "license_type": "cc0,pdm", "license": "cc0,pdm",
              "category": "sound_effect", "page_size": 8}
    try:
        body = _read_url(OPENVERSE + "?" + urlencode(params), deadline, 1024 * 1024)
    except HTTPError as error:
        if error.code not in {400, 422}:
            raise
        error.close()
        # The API distinguishes broad license_type categories from individual license slugs.
        del params["license_type"]
        body = _read_url(OPENVERSE + "?" + urlencode(params), deadline, 1024 * 1024)
    result = json.loads(body)
    return result.get("results", []) if isinstance(result, dict) else []


def _cache_paths(cache, query):
    key = hashlib.sha256(query.casefold().encode("utf-8")).hexdigest()[:24]
    return cache / f"{key}.wav", cache / f"{key}.json"


def _read_cached_effect(cache, query):
    audio, metadata = _cache_paths(cache, query)
    try:
        data = json.loads(metadata.read_text(encoding="utf-8"))
        if data.get("license") in PUBLIC_LICENSES and _duration_samples(audio) > 0:
            return {**data, "path": str(audio)}
    except (OSError, ValueError, RuntimeError, AttributeError):
        pass
    return None


def _fetch_effect(cache, query):
    deadline = time.monotonic() + NETWORK_TIMEOUT
    for result in _openverse_search(query, deadline):
        if not isinstance(result, dict):
            continue
        license_name = str(result.get("license", "")).lower()
        url = result.get("url")
        if license_name not in PUBLIC_LICENSES or not isinstance(url, str):
            continue
        try:
            body = _read_url(url, deadline, 16 * 1024 * 1024)
            audio, metadata = _cache_paths(cache, query)
            with tempfile.TemporaryDirectory(prefix=".download-", dir=cache) as tmp:
                tmp = Path(tmp)
                source = tmp / "source.media"
                converted = tmp / "effect.wav"
                source.write_bytes(body)
                _ffmpeg("-protocol_whitelist", "file", "-i", source, "-map", "0:a:0",
                        "-ac", "2", "-ar", SAMPLE_RATE, "-c:a", "pcm_s24le", converted)
                if _duration_samples(converted) <= 0:
                    continue
                details = {"source": "openverse", "license": license_name, "url": url,
                           "creator": result.get("creator"), "title": result.get("title"),
                           "license_url": result.get("license_url"),
                           "landing_url": result.get("foreign_landing_url")}
                description = tmp / "effect.json"
                description.write_text(json.dumps(details, ensure_ascii=False), encoding="utf-8")
                converted.replace(audio)
                description.replace(metadata)
                return {**details, "path": str(audio)}
        except (OSError, ValueError, RuntimeError):
            continue
    return None


def _local_effect(library, names, available):
    for path in [*(library / name for name in names), *available]:
        try:
            if path.is_file() and _duration_samples(path) > 0:
                return {"source": "kenney", "license": "cc0", "path": str(path)}
        except (OSError, ValueError, RuntimeError):
            continue
    return {"source": "unavailable", "license": None, "path": None}


def match_and_fetch_sfx(manifest, project_dir=None, *, kenney_dir=None, offline=False):
    """Return timed effects from the cache, Openverse, or the local Kenney library."""
    if isinstance(manifest, (str, Path)):
        path = Path(manifest)
        document = json.loads(path.read_text(encoding="utf-8"))
        project_dir = project_dir if project_dir is not None else path.parent
    else:
        document = manifest
    project = Path(project_dir) if project_dir is not None else Path.cwd()
    cache = project.resolve() / "sfx_cache"
    cache.mkdir(parents=True, exist_ok=True)
    library = Path(kenney_dir).resolve() if kenney_dir is not None else KENNEY_DIR
    available = sorted(path for path in library.rglob("*") if path.suffix.lower() in AUDIO_SUFFIXES)

    resolved = {}
    events = []
    online = not offline
    for shot in document["shots"]:
        raw_hint = shot.get("sfx_hint", shot.get("音效提示", ""))
        for hint in _hints(raw_hint):
            query, names = _sfx_terms(hint)
            if query not in resolved:
                effect = _read_cached_effect(cache, query)
                if effect is None and online:
                    try:
                        effect = _fetch_effect(cache, query)
                    except (HTTPError, URLError, TimeoutError, OSError):
                        online = False
                    except (ValueError, TypeError):
                        pass
                resolved[query] = effect or _local_effect(library, names, available)
            start = float(shot.get("sfx_start", shot["start"]))
            events.append({"shot_id": shot.get("id"), "hint": hint, "query": query,
                           "start": start, **resolved[query]})
    return sorted(events, key=lambda event: event["start"])


def _gain(gain):
    gain = float(gain)
    if not math.isfinite(gain):
        raise ValueError("增益必须是有限数值")
    return f"{gain:.9g}dB"


def _write_stem(source, target, output, gain=0):
    if source is not None:
        inputs = ["-i", source, "-map", "0:a:0"]
    else:
        inputs = ["-f", "lavfi", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=stereo"]
    _ffmpeg(*inputs, "-af", f"aresample={SAMPLE_RATE},volume={_gain(gain)},{_finish_length(target)}",
            "-ac", "2", "-ar", SAMPLE_RATE, "-c:a", "pcm_s24le", output)


def _microseconds(samples):
    return round(samples * 1_000_000 / SAMPLE_RATE)


def _build_sfx_stem(events, target, output, gain):
    inputs, filters, tracks, timeline = [], [], [], []
    for event in sorted(events, key=lambda item: item["start"]):
        if not event.get("path"):
            continue
        start = _samples(event["start"])
        if start >= target:
            continue
        sample_offset = _samples(event.get("source_start", 0))
        source = Path(event["path"]).resolve()
        clip_length = min(target - start, _duration_samples(source) - sample_offset)
        if event.get("duration") is not None:
            clip_length = min(clip_length, _samples(event["duration"]))
        if clip_length <= 0:
            continue
        level = float(event.get("gain_db", gain))
        index = len(tracks)
        track = f"[fx{index}]"
        fade = min(clip_length // 2, round(SAMPLE_RATE * 0.01))
        edge = f",afade=t=out:ss={clip_length - fade}:ns={fade}" if fade else ""
        inputs += ["-i", source]
        filters.append(
            f"[{index}:a:0]aformat=sample_rates={SAMPLE_RATE}:channel_layouts=stereo,"
            f"atrim=start_sample={sample_offset}:end_sample={sample_offset + clip_length},"
            f"asetpts=PTS-STARTPTS,volume={_gain(level)}{edge},adelay={start}S:all=1{track}"
        )
        tracks.append(track)
        timeline.append({
            **event, "path": str(source), "gain_db": level, "start": start / SAMPLE_RATE,
            "name": event.get("name") or event.get("hint") or source.stem,
            "volume": 10 ** (level / 20),
            "end": (start + clip_length) / SAMPLE_RATE, "duration": clip_length / SAMPLE_RATE,
            "source_start": sample_offset / SAMPLE_RATE,
            "start_sample": start, "end_sample": start + clip_length, "duration_samples": clip_length,
            "start_us": _microseconds(start), "end_us": _microseconds(start + clip_length),
            "duration_us": _microseconds(start + clip_length) - _microseconds(start),
            "source_start_us": _microseconds(sample_offset),
        })
    if not filters:
        _write_stem(None, target, output)
    else:
        summed = f"amix=inputs={len(tracks)}:normalize=0," if len(tracks) > 1 else ""
        filters.append("".join(tracks) + summed + _finish_length(target) + "[sfx]")
        _ffmpeg(*inputs, "-filter_complex", ";".join(filters), "-map", "[sfx]",
                "-c:a", "pcm_s24le", output)
    return timeline


def _master(stems, target, output):
    inputs = [arg for path in stems for arg in ("-i", path)]
    mix = "[0:a][1:a][2:a]amix=inputs=3:normalize=0"
    scan = _run(["ffmpeg", "-hide_banner", "-nostdin", *inputs, "-filter_complex",
                 f"{mix},{LOUDNORM}:print_format=json[measure]", "-map", "[measure]",
                 "-f", "null", "-"]).stderr
    measurement = json.loads(re.findall(r'\{\s*"input_i"[^{}]+\}', scan)[-1])
    fields = {"measured_I": "input_i", "measured_TP": "input_tp", "measured_LRA": "input_lra",
              "measured_thresh": "input_thresh", "offset": "target_offset"}
    measured = []
    for option, field in fields.items():
        number = float(measurement[field])
        if math.isfinite(number):
            measured.append(f"{option}={number}")
    # Silence and sub-block clips can lack integrated loudness. The second pass still
    # runs using loudnorm's dynamic mode when there are no usable measurements.
    params = ":" + ":".join(measured) + ":linear=true" if len(measured) == len(fields) else ":linear=false"
    output_filter = f"{mix},{LOUDNORM}{params},aresample={SAMPLE_RATE},{_finish_length(target)}[master]"
    _ffmpeg(*inputs, "-filter_complex", output_filter, "-map", "[master]",
            "-ac", "2", "-ar", SAMPLE_RATE, "-c:a", "pcm_s24le", output)


def mix_master_audio(voiceover_path, bgm_path, sfx_events, duration_sec, project_dir, *,
                     vo_gain_db=0.0, bgm_gain_db=-13.0, sfx_gain_db=-9.0, bgm_is_fitted=False):
    """Write length-matched dialogue, music, SFX, final WAVs and importable event positions."""
    target = _samples(duration_sec)
    if target <= 0:
        raise ValueError("目标片长必须大于 0")
    output = Path(project_dir).resolve() / "stems"
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mix-", dir=output) as temp:
        temp = Path(temp)
        vo, bgm, sfx, master = (temp / name for name in ("vo_stem.wav", "bgm_stem.wav",
                                                         "sfx_stem.wav", "mix_final.wav"))
        _write_stem(voiceover_path, target, vo, vo_gain_db)
        music = bgm_path
        if music is not None and not bgm_is_fitted:
            music = fit_bgm_to_duration(music, target / SAMPLE_RATE, temp / "fitted.wav")
        _write_stem(music, target, bgm, bgm_gain_db)
        timeline = _build_sfx_stem(sfx_events or [], target, sfx, sfx_gain_db)
        _master([vo, bgm, sfx], target, master)
        event_file = temp / "sfx_timeline.json"
        event_file.write_text(json.dumps({"sample_rate": SAMPLE_RATE, "events": timeline},
                                         ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for path in (vo, bgm, sfx, master, event_file):
            path.replace(output / path.name)
    return {"vo_stem": str(output / vo.name), "bgm_stem": str(output / bgm.name),
            "sfx_stem": str(output / sfx.name), "mix_final": str(output / master.name),
            "sfx_timeline": str(output / event_file.name), "sfx_events": timeline,
            "duration": target / SAMPLE_RATE}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fit = commands.add_parser("fit-bgm", help="适配 BGM 长度及口播避让")
    fit.add_argument("bgm")
    fit.add_argument("duration", type=float)
    fit.add_argument("output")
    match = commands.add_parser("match-sfx", help="按 manifest 匹配音效")
    match.add_argument("manifest")
    match.add_argument("--project-dir")
    mix = commands.add_parser("mix", help="导出分轨和响度标准化总混音")
    mix.add_argument("--manifest")
    mix.add_argument("--project-dir")
    mix.add_argument("--voiceover")
    mix.add_argument("--bgm")
    mix.add_argument("--duration", type=float)
    mix.add_argument("--vo-gain-db", type=float, default=0.0)
    mix.add_argument("--bgm-gain-db", type=float, default=-13.0)
    mix.add_argument("--sfx-gain-db", type=float, default=-9.0)
    for command in (match, mix):
        command.add_argument("--offline", action="store_true")
        command.add_argument("--kenney-dir")
    args = parser.parse_args(argv)
    try:
        if args.command == "fit-bgm":
            result = str(fit_bgm_to_duration(args.bgm, args.duration, args.output))
        elif args.command == "match-sfx":
            result = match_and_fetch_sfx(args.manifest, args.project_dir, kenney_dir=args.kenney_dir,
                                         offline=args.offline)
        else:
            doc = json.loads(Path(args.manifest).read_text(encoding="utf-8")) if args.manifest else {}
            project_dir = args.project_dir or (Path(args.manifest).parent if args.manifest else Path.cwd())
            duration = args.duration if args.duration is not None else doc.get("duration")
            if duration is None:
                parser.error("mix 需要 --duration，或包含 duration 的 --manifest")
            events = match_and_fetch_sfx(doc, project_dir, kenney_dir=args.kenney_dir,
                                         offline=args.offline) if doc else []
            voiceover = args.voiceover or doc.get("voiceover")
            if voiceover and not Path(voiceover).is_absolute() and not args.voiceover:
                voiceover = Path(args.manifest).parent / voiceover
            result = mix_master_audio(voiceover, args.bgm, events, duration, project_dir,
                                      vo_gain_db=args.vo_gain_db, bgm_gain_db=args.bgm_gain_db,
                                      sfx_gain_db=args.sfx_gain_db)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
