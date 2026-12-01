import io
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from video_workbench import analysis, media
from video_workbench.__main__ import main


class SearchTest(unittest.TestCase):
    def test_quality_size_and_combined_goals(self):
        def evaluate(crf):
            return analysis.Trial(crf, 60 - crf, (64 - crf) / 64)

        for targets, expected in (
            (analysis.Targets(0.5), 32),
            (analysis.Targets(max_mb=34), 26),
            (analysis.Targets(0.5, 34), 32),
            (analysis.Targets(0.5, 27), None),
        ):
            with self.subTest(targets=targets):
                result = analysis.search(1, 51, 19, targets, evaluate)
                self.assertEqual(result.crf if result else None, expected)

    def test_targets_validate(self):
        for values in ((None, None), (float("nan"), None), (1.01, None), (None, float("inf")), (None, 0)):
            with self.assertRaises(media.MediaError):
                analysis.Targets(*values)
        self.assertEqual(analysis.Targets(0).min_ssim, 0)

    def test_no_match_is_not_success(self):
        output = io.StringIO()
        with patch.object(analysis, "analyze", return_value=analysis.Report(3, 12, None)), redirect_stdout(output):
            self.assertEqual(main(["analyze", "source.mp4", "--max-mb", "200"]), 3)
        self.assertIn("No tested CRF met the targets.", output.getvalue())

    def test_sample_ranges(self):
        self.assertEqual(analysis.sample_segments(1), [None])
        self.assertEqual(analysis.sample_segments(6), [(1, 4)])
        for duration in (8, 12, 100):
            previous_end = 0
            for start, length in analysis.sample_segments(duration):
                self.assertGreaterEqual(start, previous_end)
                self.assertLessEqual(length, 4)
                previous_end = start + length
            self.assertLessEqual(previous_end, duration)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg not installed")
class AnalyzeIntegrationTest(unittest.TestCase):
    def test_seek_aligns_lossless_segments_and_keeps_source(self):
        encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True)
        if "libx264" not in encoders:
            self.skipTest("libx264 not installed")
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "clip.mkv"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=12:d=13",
                            "-f", "lavfi", "-i", "sine=frequency=1000:d=13", "-c:v", "libx264",
                            "-g", "120", "-c:a", "aac", str(source)], check=True)
            before = source.read_bytes()
            seen = []
            report = analysis.analyze(source, "social", analysis.Targets(min_ssim=1), 0, on_trial=seen.append)
            self.assertEqual(report.samples, 3)
            self.assertEqual(report.seconds, 12)
            self.assertEqual(seen[0].score, 1)
            self.assertEqual(report.recommended.crf, 0)
            self.assertEqual(source.read_bytes(), before)
            self.assertEqual(list(source.parent.iterdir()), [source])
