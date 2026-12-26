"""检查发布素材，并用 FFmpeg 烧入随变角标。"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from fractions import Fraction
from pathlib import Path

BADGE_SECONDS = 3.2
BADGE_NAME = "suibian_badge_3s.png"
BADGE_TEXT = "抖音随变AI生成"
TITLE_TAG = "#随变 AI 创作计划"
CHECKLIST_NAME = "随变参赛发布清单.txt"
COMPETITORS = (
    "可灵", "Kling", "即梦", "Seedance", "Sora", "Runway", "Pika", "Vidu", "海螺",
    "Hailuo", "Luma Dream Machine", "Veo", "PixVerse", "Wan 2", "通义万相",
)
FONTS = (
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)


def run_media(*args, **kwargs):
    return subprocess.run([str(arg) for arg in args], check=True, **kwargs)


def probe(path):
    result = run_media("ffprobe", "-v", "error", "-show_streams", "-show_format",
                       "-of", "json", path, capture_output=True, text=True)
    return json.loads(result.stdout)


def media_stream(data, kind):
    return next((s for s in data["streams"] if s["codec_type"] == kind
                 and not s.get("disposition", {}).get("attached_pic")), None)


def stream_duration(data, stream):
    for value in (stream.get("duration"), data.get("format", {}).get("duration")):
        if value not in (None, "N/A") and float(value) > 0:
            return float(value)
    raise ValueError("读不到媒体时长")


def video_size(stream):
    rotation = next((s.get("rotation") for s in stream.get("side_data_list", [])
                     if "rotation" in s), stream.get("tags", {}).get("rotate", 0))
    size = int(stream["width"]), int(stream["height"])
    return size[::-1] if int(rotation) % 180 else size


def video_fps(stream):
    for key in ("avg_frame_rate", "r_frame_rate"):
        try:
            rate = Fraction(stream.get(key, "0"))
        except (ValueError, ZeroDivisionError):
            continue
        if rate > 0:
            return rate
    return Fraction(30)


def cjk_font(size, font_path=None):
    from PIL import ImageFont

    for path in (str(font_path),) if font_path else FONTS:
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    raise ValueError("找不到中文字体，请用 --font 指定 .ttf 或 .ttc 文件")


def badge_position(width, height, badge_width, badge_height):
    return (max(0, width - badge_width - 48), min(120, max(0, height - badge_height)))


def create_badge(path, width=1080, font_path=None):
    from PIL import Image, ImageDraw

    size = max(12, min(48, round(width * 0.039), width // 10))
    scale = 3
    font = cjk_font(size * scale, font_path)
    box = font.getbbox(BADGE_TEXT)
    pad_x, pad_y = round(size * 0.62) * scale, round(size * 0.36) * scale
    w, h = box[2] - box[0] + 2 * pad_x, box[3] - box[1] + 2 * pad_y
    image = Image.new("RGBA", (w, h))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=h // 2, fill=(18, 20, 28, 211))
    draw.text((pad_x - box[0], pad_y - box[1]), BADGE_TEXT, font=font,
              fill=(255, 255, 255, 255))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.resize((round(w / scale), round(h / scale)), Image.Resampling.LANCZOS).save(path)
    return path


def competitor_hits(content):
    normalized = unicodedata.normalize("NFKC", content)
    return [term for term in COMPETITORS
            if re.search(term if not term.isascii() else rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])",
                         normalized, flags=re.IGNORECASE)]


def write_checklist(path, title, source_seconds, seconds, width, height, hits, scan_text, credit):
    duration_ok = seconds >= 30
    resolution_ok = min(width, height) >= 720
    word_ok = bool(scan_text.strip()) and not hits
    title = title.strip() or "待填作品标题"
    tagged = title if TITLE_TAG in title else f"{title} {TITLE_TAG}"
    status = lambda ok: "通过" if ok else "待处理"
    text = [
        f"发布标题　{tagged}",
        "",
        f"[{status(duration_ok)}] 时长 {seconds:.3f}s（原画面 {source_seconds:.3f}s，要求至少 30s）",
        f"[{status(resolution_ok)}] 分辨率 {width}×{height}（短边至少 720px）",
        f"[{status(word_ok)}] 脚本与标题竞品词　"
        + ("、".join(hits) if hits else "未命中" if scan_text.strip() else "缺少脚本或台词文本，请补查"),
        "[ ] 确认成片前 3.2 秒右上角可见「抖音随变AI生成」",
        "[ ] 发布时勾选「内容由AI生成」",
        "[ ] 发布后 72 小时内必填问卷提报，发布当天设提醒",
        "发布时间 ________　问卷提报截止时间（发布时间 + 72 小时）________",
    ]
    if credit:
        text.extend(("", credit.strip()))
    path.write_text("\n".join(text) + "\n", encoding="utf-8")
    return duration_ok, resolution_ok, word_ok


def package_video(video, output_dir, *, mode="daily", title="", script_text="",
                  pad_short=False, audio=None, font_path=None, credit="", output=None):
    video, output_dir = Path(video).resolve(), Path(output_dir).resolve()
    data = probe(video)
    stream = media_stream(data, "video")
    if not stream:
        raise ValueError(f"没有视频流：{video}")
    source_seconds = stream_duration(data, stream)
    width, height = video_size(stream)
    if mode not in ("daily", "suibian"):
        raise ValueError(f"未知模式：{mode}")
    suibian = mode == "suibian"
    output_dir.mkdir(parents=True, exist_ok=True)
    output = Path(output).resolve() if output else output_dir / ("随变参赛成片.mp4" if suibian else "日常成片.mp4")
    if output == video or (audio and output == Path(audio).resolve()):
        raise ValueError("成片输出路径不能覆盖输入")
    output.parent.mkdir(parents=True, exist_ok=True)
    badge = create_badge(output_dir / BADGE_NAME, width, font_path) if suibian else None
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".guard-") as temp:
        staged = Path(temp) / "video.mp4"
        if not suibian and audio is None and video.suffix.lower() == ".mp4":
            shutil.copyfile(video, staged)
        else:
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", video]
            if audio:
                cmd += ["-i", audio]
            if badge:
                cmd += ["-i", badge]
            pad = float(pad_short and suibian) * max(0.0, 30.5 - source_seconds)
            filters = []
            if pad:
                # Add one frame of headroom so non-integer frame rates also reach 30.5 seconds.
                filters.append(f"tpad=stop_mode=clone:stop_duration={pad + float(1 / video_fps(stream)):.9f}")
            if width % 2 or height % 2:
                filters.append("pad=ceil(iw/2)*2:ceil(ih/2)*2")
            if badge:
                from PIL import Image

                filters = ["setpts=PTS-STARTPTS", *filters]
                with Image.open(badge) as png:
                    x, y = badge_position(width, height, *png.size)
                badge_index = 2 if audio else 1
                graph = (f"[0:v:0]{','.join(filters)}[base];[base][{badge_index}:v:0]"
                         f"overlay=x={x}:y={y}:enable='lt(t,{BADGE_SECONDS})'[picture]")
                cmd += ["-filter_complex", graph, "-map", "[picture]"]
            else:
                cmd += ["-map", "0:v:0"]
                if filters:
                    cmd += ["-vf", ",".join(filters)]
            audio_data = probe(audio) if audio else data
            if media_stream(audio_data, "audio"):
                cmd += ["-map", "1:a:0" if audio else "0:a:0", "-af", "apad",
                        "-c:a", "aac", "-b:a", "192k", "-shortest"]
            elif audio:
                raise ValueError(f"没有音频流：{audio}")
            cmd += ["-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt",
                    "yuv420p", "-movflags", "+faststart", staged]
            run_media(*cmd)
        result = probe(staged)
        rendered = media_stream(result, "video")
        seconds = stream_duration(result, rendered)
        width, height = video_size(rendered)
        if suibian and pad_short and seconds < 30.5:
            raise ValueError(f"定格后未达到 30.5 秒，实际 {seconds:.6f}s")
        staged.replace(output)
    if not suibian:
        print(f"日常成片　{output}")
        return {"video": output, "duration": seconds, "badge": None, "checks": None}
    checklist = output_dir / CHECKLIST_NAME
    hits = competitor_hits(title + "\n" + script_text)
    checks = write_checklist(checklist, title, source_seconds, seconds, width, height,
                             hits, script_text, credit)
    for ok, message in zip(checks, (f"成片不足 30 秒（{seconds:.3f}s），可加 --pad-short",
                                    "画面短边不足 720px",
                                    f"脚本或标题命中竞品词：{'、'.join(hits)}" if hits else "缺少脚本文本")):
        if not ok:
            print(f"⚠ 随变参赛检查未通过　{message}", file=sys.stderr)
    print(f"随变成片　{output}\n发布清单　{checklist}")
    return {"video": output, "duration": seconds, "badge": badge, "checks": checks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--mode", choices=("daily", "suibian"), default="daily")
    parser.add_argument("--title", default="")
    parser.add_argument("--script", type=Path)
    parser.add_argument("--audio", type=Path, help="已混好的音频，可替换原视频音轨")
    parser.add_argument("--font", type=Path)
    parser.add_argument("--credit", type=Path)
    parser.add_argument("--pad-short", action="store_true", help="不足 30.5 秒时在片尾补定格")
    args = parser.parse_args()
    try:
        result = package_video(args.video, args.output_dir, mode=args.mode, title=args.title,
                               script_text=args.script.read_text(encoding="utf-8-sig") if args.script else "",
                               audio=args.audio, pad_short=args.pad_short, font_path=args.font,
                               credit=args.credit.read_text(encoding="utf-8-sig") if args.credit else "")
    except (OSError, ValueError, subprocess.CalledProcessError, ImportError) as exc:
        parser.exit(1, f"错误　{exc}\n")
    return 2 if result["checks"] and not all(result["checks"]) else 0


if __name__ == "__main__":
    sys.exit(main())
