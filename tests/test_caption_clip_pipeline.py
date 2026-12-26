import json
import math
import re
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

from caption_clip_pipeline import export_project_subtitles, extract_clip, suggest_highlight_clips


class SubtitleTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def test_srt_timestamps_and_all_ass_styles(self):
        project = {
            "lines": [{"text": "关键一步，马上开始", "keywords": "关键、马上"},
                      {"text": "留住停顿"}],
            "alignment": "segments",
            "cues": [{"id": 1, "start": 3599.8764, "end": 3601.2341},
                     {"id": 2, "start": 3601.9996, "end": 3603.0}],
        }
        styles = set()
        for preset in ("viral_gold", "apple_clean", "cinema_sub"):
            with self.subTest(preset=preset):
                meta = export_project_subtitles(project, self.root, preset)
                self.assertEqual(meta["subtitle_count"], 2)
                self.assertEqual(meta["duration_sec"], 3603.0)
                srt_path = self.root / "subtitles/subtitles.srt"
                self.assertTrue(srt_path.samefile(meta["srt_path"]))
                srt = srt_path.read_text(encoding="utf-8")
                stamps = re.findall(r"(?m)^\d{2}:[0-5]\d:[0-5]\d,\d{3} --> "
                                    r"\d{2}:[0-5]\d:[0-5]\d,\d{3}$", srt)
                self.assertEqual(stamps, ["00:59:59,876 --> 01:00:01,234",
                                          "01:00:02,000 --> 01:00:03,000"])
                self.assertEqual(srt.split("\n\n")[0].splitlines(), ["1", stamps[0], "关键一步，马上开始"])
                ass_path = self.root / "subtitles/subtitles_styled.ass"
                self.assertTrue(ass_path.samefile(meta["ass_path"]))
                ass = ass_path.read_text(encoding="utf-8").splitlines()
                self.assertIn("PlayResX: 1080", ass)
                self.assertIn("PlayResY: 1920", ass)
                fields = next(s[8:].split(", ") for s in ass if s.startswith("Format: Name"))
                style = dict(zip(fields, next(s[7:].split(",") for s in ass if s.startswith("Style:"))))
                self.assertEqual((style["Name"], style["Alignment"], style["MarginV"]), (preset, "2", "220"))
                styles.add((style["Fontsize"], style["Outline"], style["BackColour"]))
                if preset == "cinema_sub":
                    self.assertEqual(style["BorderStyle"], "3")
                first = next(s for s in ass if s.startswith("Dialogue:"))
                self.assertIn(f"0:59:59.88,1:00:01.23,{preset},", first)
                color = re.search(r"\{\\c&H([0-9A-F]{6})&\}关键", first).group(1)
                self.assertNotEqual(color, style["PrimaryColour"][-6:])
                self.assertIn(r"{\c&H" + color + "&}马上", first)
                self.assertEqual(sum(map(int, re.findall(r"\{\\k(\d+)\}", first))), 135)
        self.assertEqual(len(styles), 3)

    def test_estimated_timing_and_automatic_emphasis(self):
        meta = export_project_subtitles({"lines": ["一二三四五，六七八九！", "电脑关机"]}, self.root)
        self.assertEqual(meta["duration_sec"], 2.889)
        srt = Path(meta["srt_path"]).read_text()
        self.assertIn("00:00:00,000 --> 00:00:02,000", srt)
        self.assertIn("00:00:02,000 --> 00:00:02,889", srt)
        ass = Path(meta["ass_path"]).read_text()
        self.assertRegex(ass, r"\{\\c&H47D7FF&\}\w+")

    def test_partial_alignment_and_split_cues(self):
        project = {"lines": ["开头", "这句根据空隙估时", "最后一句"],
                   "alignment": {"cues": [{"line_id": 1, "start_sec": 0.25, "end_sec": 1.0},
                                          {"line_id": 3, "text": "最后", "start": 1.5, "end": 2},
                                          {"line_id": 3, "text": "一句", "start": 2, "end": 3}]}}
        meta = export_project_subtitles(project, self.root)
        self.assertEqual(meta["subtitle_count"], 4)
        self.assertIn("00:00:01,000 --> 00:00:01,500\n这句根据空隙估时", Path(meta["srt_path"]).read_text())

    def test_invalid_export_preserves_previous_pair(self):
        meta = export_project_subtitles({"lines": ["原稿"]}, self.root)
        paths = [Path(meta[k]) for k in ("srt_path", "ass_path")]
        original = [p.read_bytes() for p in paths]
        with self.assertRaises(ValueError):
            export_project_subtitles({"cues": [{"start": 3, "end": 2, "text": "无效"}]}, self.root)
        self.assertEqual([p.read_bytes() for p in paths], original)


class ClipTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def make_wav(self, name, sections):
        rate = 8000
        path = self.root / name
        with wave.open(str(path), "wb") as out:
            out.setparams((1, 2, rate, 0, "NONE", ""))
            for seconds, hz in sections:
                block = b"".join(struct.pack("<h", round(12000 * math.sin(2 * math.pi * hz * i / rate)))
                                 for i in range(rate))
                out.writeframes(block * seconds)
        return path

    def test_75_second_pause_and_sample_accurate_extraction(self):
        source = self.make_wav("长素材.wav", [(34, 290), (4, 0), (37, 431)])
        result = suggest_highlight_clips(source)
        self.assertEqual(result["duration_sec"], 75)
        first, second = result["clips"]
        self.assertEqual([first["index"], second["index"]], [1, 2])
        self.assertAlmostEqual(first["end_sec"], 36, delta=0.01)
        self.assertEqual((first["start_sec"], second["end_sec"]), (0, 75))
        self.assertEqual(first["end_sec"], second["start_sec"])
        for clip, voiced in ((first, 34), (second, 37)):
            duration = clip["end_sec"] - clip["start_sec"]
            self.assertAlmostEqual(clip["duration_sec"], duration)
            self.assertTrue(30 <= duration <= 50)
            self.assertAlmostEqual(clip["speech_density"], voiced / duration, places=4)
            self.assertTrue(clip["label"])

        output = self.root / "选段/第二段.wav"
        extract_clip(source, second["start_sec"], second["end_sec"], output)
        with wave.open(str(source)) as original, wave.open(str(output)) as selected:
            rate = original.getframerate()
            start = round(second["start_sec"] * rate)
            frames = original.getnframes() - start
            self.assertEqual(selected.getnframes(), frames)
            original.setpos(start)
            self.assertEqual(selected.readframes(frames), original.readframes(frames))

    def test_unusable_audio_and_no_pause_fallback(self):
        quiet = self.make_wav("quiet.wav", [(75, 0)])
        self.assertEqual(suggest_highlight_clips(quiet)["clips"], [])
        source = self.make_wav("voice.wav", [(75, 440)])
        self.assertEqual(suggest_highlight_clips(source, 80, 90)["clips"], [])
        clips = suggest_highlight_clips(source, 30, 38)["clips"]
        self.assertEqual([c["duration_sec"] for c in clips], [37.5, 37.5])
        self.assertTrue(all(c["speech_density"] == 1 for c in clips))
        with self.assertRaises(ValueError):
            suggest_highlight_clips(source, 50, 30)
        with self.assertRaises(ValueError):
            extract_clip(source, 0, 76, self.root / "bad.wav")
        with self.assertRaises(ValueError):
            extract_clip(source, 10, 11, source)

    def test_non_keyframe_video_cut(self):
        source, target = self.root / "input.mp4", self.root / "clip.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=96x64:rate=10", "-f", "lavfi", "-i", "sine=frequency=600",
                        "-t", "3", "-c:v", "libx264", "-g", "100", "-sc_threshold", "0",
                        "-c:a", "aac", str(source)], check=True)
        spans = suggest_highlight_clips(source, 1, 2)["clips"]
        self.assertEqual(len(spans), 2)
        extract_clip(source, 1.3, 2.6, target)
        streams = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(target)]))["streams"]
        self.assertEqual([s["codec_type"] for s in streams], ["video", "audio"])
        self.assertEqual(int(streams[0]["nb_frames"]), 13)
        for stream in streams:
            self.assertAlmostEqual(float(stream["duration"]), 1.3, delta=0.04)

        def first_frame(path, start):
            return subprocess.check_output(["ffmpeg", "-v", "error", "-ss", start, "-i", str(path),
                                            "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-"])
        actual = first_frame(target, "0")
        expected = first_frame(source, "1.3")
        self.assertEqual(len(actual), 96 * 64)
        self.assertEqual(len(expected), len(actual))
        self.assertLess(sum(abs(a - b) for a, b in zip(actual, expected)) / len(actual), 2)


if __name__ == "__main__":
    unittest.main()
