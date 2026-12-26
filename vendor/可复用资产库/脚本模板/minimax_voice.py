#!/usr/bin/env python3
"""
Reusable MiniMax Voice Clone + Per-Line TTS Generator.
Reads MINIMAX_API_KEY from the environment or the local MiniMax configuration.
"""

import argparse
import binascii
import json
import os
import subprocess
import urllib.request
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parents[3] / ".env.minimax"
VOICE_STATE = ENV_FILE.parent / "data" / "minimax_voice_state.json"
BASE_URL = "https://api.minimaxi.com/v1"


def load_api_key() -> str:
    if os.environ.get("MINIMAX_API_KEY"):
        return os.environ["MINIMAX_API_KEY"].strip()
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("MINIMAX_API_KEY="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("MINIMAX_API_KEY not found")


def post_json(endpoint: str, payload: dict, api_key: str) -> dict:
    url = f"{BASE_URL}/{endpoint}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def upload_voice_sample(sample_path: Path, api_key: str) -> int:
    cmd = [
        "curl", "-sS", "-X", "POST", f"{BASE_URL}/files/upload",
        "-H", f"Authorization: Bearer {api_key}",
        "-F", "purpose=voice_clone",
        "-F", f"file=@{sample_path}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    if data.get("base_resp", {}).get("status_code") != 0:
        raise RuntimeError(f"Upload failed: {data}")
    return data["file"]["file_id"]


def clone_voice(sample_path: Path, voice_id: str, api_key: str) -> dict:
    file_id = upload_voice_sample(sample_path, api_key)
    print(f"Uploaded sample -> file_id={file_id}")
    res = post_json(
        "voice_clone",
        {
            "file_id": file_id,
            "voice_id": voice_id,
            "need_noise_reduction": True,
            "need_volume_normalization": True,
        },
        api_key,
    )
    if res.get("base_resp", {}).get("status_code") != 0:
        raise RuntimeError(f"Clone failed: {res}")
    state = {
        "voice_id": voice_id,
        "file_id": file_id,
        "source_sample": str(sample_path),
    }
    VOICE_STATE.parent.mkdir(parents=True, exist_ok=True)
    VOICE_STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Cloned voice_id={voice_id} successfully!")
    return state


def probe_duration(path: Path) -> float:
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(p.stdout.strip())


def synth_line(text: str, out_mp3: Path, voice_id: str, api_key: str, model="speech-02-hd", speed=1.12) -> float:
    res = post_json(
        "t2a_v2",
        {
            "model": model,
            "text": text,
            "stream": False,
            "output_format": "hex",
            "voice_setting": {
                "voice_id": voice_id,
                "speed": speed,
                "vol": 1.0,
                "pitch": 0,
            },
            "audio_setting": {
                "sample_rate": 44100,
                "bitrate": 128000,
                "format": "mp3",
                "channel": 1,
            },
        },
        api_key,
    )
    if res.get("base_resp", {}).get("status_code") != 0:
        raise RuntimeError(f"TTS failed: {res}")
    audio_hex = res.get("data", {}).get("audio", "")
    if not audio_hex:
        raise RuntimeError(f"No audio in response: {list(res.keys())}")
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    out_mp3.write_bytes(binascii.unhexlify(audio_hex))
    dur = probe_duration(out_mp3)
    return dur


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--clone", type=str, help="Path to voice sample to clone")
    parser.add_argument("--voice-id", type=str, default="your_voice_id")
    parser.add_argument("--script", type=str, help="Path to text file with one line per paragraph")
    parser.add_argument("--out-dir", type=str, help="Directory to write line_XX.mp3 + vo_timing.json")
    parser.add_argument("--model", type=str, default="speech-02-hd")
    parser.add_argument("--speed", type=float, default=1.12)
    args = parser.parse_args()

    api_key = load_api_key()

    if args.clone:
        clone_voice(Path(args.clone), args.voice_id, api_key)

    if args.script and args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        lines = [ln.strip() for ln in Path(args.script).read_text(encoding="utf-8").splitlines() if ln.strip()]
        results = []
        for i, text in enumerate(lines, 1):
            mp3 = out_dir / f"line_{i:02d}.mp3"
            dur = synth_line(text, mp3, args.voice_id, api_key, model=args.model, speed=args.speed)
            print(f"[{i}/{len(lines)}] {dur:.3f}s -> {mp3.name}: {text[:24]}...")
            results.append({"index": i, "file": str(mp3), "duration": round(dur, 4), "text": text})
        (out_dir / "vo_timing.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Total VO speech duration: {sum(r['duration'] for r in results):.2f}s across {len(results)} lines")


if __name__ == "__main__":
    main()
