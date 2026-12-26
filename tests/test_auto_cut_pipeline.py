import json
import math
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

from auto_cut_pipeline import analyze_silences, auto_trim_media


RATE = 16000
# Four distinct voiced test signals (3 s total), separated by three 1 s pauses.
PHRASES = [(0.75, 173), (1, 0), (0.75, 229), (1, 0),
           (0.75, 307), (1, 0), (0.75, 389)]


def make_wav(path, parts):
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        for duration, pitch in parts:
            data = bytearray()
            for i in range(round(duration * RATE)):
                phase = 2 * math.pi * pitch * i / RATE
                amplitude = 8000 * (0.8 + 0.2 * math.sin(2 * math.pi * 5 * i / RATE))
                data.extend(struct.pack("<h", round(amplitude * (math.sin(phase) +
                                                                0.25 * math.sin(2 * phase)))))
            out.writeframes(data)


def pcm(path):
    with wave.open(str(path), "rb") as stream:
        return stream.readframes(stream.getnframes()), stream.getframerate()


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *args],
                          check=True, capture_output=True).stdout


class AutoCutPipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "口播 原稿.wav"
        self.out = self.root / "精剪.wav"

    def test_silences_report_and_intact_speech_in_real_wav(self):
        make_wav(self.source, PHRASES)
        preview = analyze_silences(self.source)
        self.assertEqual(preview["silence_count"], 3)
        self.assertEqual(preview["original_duration"], 6.0)
        expected = [(0, 0.87), (1.63, 2.62), (3.38, 4.37), (5.13, 6)]
        self.assertEqual(len(preview["keep_segments"]), len(expected))
        for actual, pair in zip(preview["keep_segments"], expected):
            for a, b in zip(actual, pair):
                self.assertAlmostEqual(a, b, delta=0.001)
        self.assertAlmostEqual(preview["saved_seconds"], 2.28, delta=0.002)
        self.assertAlmostEqual(preview["saved_percent"], 38.0, delta=0.05)

        report = auto_trim_media(self.source, self.out)
        self.assertTrue(report["changed"])
        self.assertEqual(report, json.loads(Path(report["report_path"]).read_text()))
        original, _ = pcm(self.source)
        output, rate = pcm(self.out)
        duration = len(output) / (2 * rate)
        self.assertEqual(rate, RATE)
        self.assertTrue(3.2 <= duration <= 4.0, duration)
        self.assertAlmostEqual(duration, 3 + 3 * (0.18 - 0.008), delta=0.002)
        self.assertAlmostEqual(report["trimmed_duration"], duration, places=5)
        self.assertAlmostEqual(report["saved_seconds"], 6 - duration, places=5)
        self.assertAlmostEqual(report["speedup_ratio"], 6 / duration, places=5)
        # Locate the central 730 ms of each phrase, sample-for-sample and in order.
        cursor = 0
        for start in (0, 1.75, 3.5, 5.25):
            word = original[2 * round((start + 0.01) * RATE):2 * round((start + 0.74) * RATE)]
            pos = output.find(word, cursor)
            self.assertGreaterEqual(pos, cursor)
            cursor = pos + len(word)
        self.assertEqual(analyze_silences(self.out)["silence_count"], 0)

    def test_byte_copy_and_subthreshold_savings(self):
        for pause in (0, 0.36):
            with self.subTest(pause=pause):
                make_wav(self.source, [(0.5, 200), (pause, 0), (0.5, 330)])
                report = auto_trim_media(self.source, self.out)
                self.assertFalse(report["changed"])
                self.assertEqual(report["silence_count"], int(pause > 0))
                self.assertEqual(report["saved_seconds"], 0)
                self.assertEqual(report["keep_segments"], [[0.0, report["original_duration"]]])
                self.assertAlmostEqual(report["original_duration"], 1 + pause)
                self.assertEqual(self.source.read_bytes(), self.out.read_bytes())

    def test_edge_pauses_and_overlapping_margins(self):
        make_wav(self.source, [(0.5, 0), (0.5, 240), (0.1, 0), (0.5, 350), (0.5, 0)])
        report = analyze_silences(self.source, min_silence_sec=0.08)
        self.assertEqual(report["silence_count"], 3)
        self.assertEqual(len(report["keep_segments"]), 1)
        self.assertAlmostEqual(report["keep_segments"][0][0], 0.38, delta=0.001)
        self.assertAlmostEqual(report["keep_segments"][0][1], 1.72, delta=0.001)
        clipped = auto_trim_media(self.source, self.out, min_silence_sec=0.08,
                                  margin_sec=0.02, max_keep_silence=0.01)
        self.assertAlmostEqual(clipped["trimmed_duration"], 1.022, delta=0.001)

    def test_missing_path_and_unusable_audio(self):
        for call in (lambda: analyze_silences(self.source),
                     lambda: auto_trim_media(self.source, self.out)):
            with self.assertRaises(FileNotFoundError):
                call()
        self.out.write_bytes(b"previous output")
        before = set(self.root.iterdir())
        self.source.write_bytes(b"invalid WAV")
        with self.assertRaises(RuntimeError):
            auto_trim_media(self.source, self.out)
        make_wav(self.source, [(1, 0)])
        self.assertEqual(analyze_silences(self.source)["keep_segments"], [])
        with self.assertRaisesRegex(ValueError, "静音"):
            auto_trim_media(self.source, self.out)
        with self.assertRaises(ValueError):
            auto_trim_media(self.source, self.source)
        self.assertEqual(self.out.read_bytes(), b"previous output")
        self.assertEqual(set(self.root.iterdir()), before | {self.source})

    def test_compressed_audio_and_video_outputs(self):
        make_wav(self.source, PHRASES)
        video = self.root / "原稿.mp4"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=96x64:rate=25:duration=6",
               "-i", self.source, "-c:v", "libx264", "-c:a", "aac", video)
        for ext in (".mp3", ".m4a", ".mp4", ".mov"):
            with self.subTest(ext=ext):
                dest = self.out.with_suffix(ext)
                has_video = ext in (".mp4", ".mov")
                fixture = self.root / ("输入" + ext)
                ffmpeg("-i", video if has_video else self.source, fixture)
                report = auto_trim_media(fixture, dest)
                self.assertTrue(report["changed"])
                self.assertTrue(3.2 <= report["trimmed_duration"] <= 4.0)
                data = ffmpeg("-i", dest, "-map", "0:a:0", "-f", "s16le", "-")
                self.assertGreater(len(data), RATE * 3 * 2)
                self.assertNotEqual(data, bytes(len(data)))
                if has_video:
                    raw = ffmpeg("-i", dest, "-map", "0:v:0", "-pix_fmt", "gray",
                                 "-f", "rawvideo", "-")
                    self.assertAlmostEqual(len(raw) / (96 * 64 * 25),
                                           len(data) / (2 * RATE), delta=0.12)


if __name__ == "__main__":
    unittest.main()
