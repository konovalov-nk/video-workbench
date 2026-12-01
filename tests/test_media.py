import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from threading import Event
from unittest.mock import patch

from video_workbench import media
from video_workbench.__main__ import main


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def touch(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"not a real video")
        return path


class SelectionTest(WorkspaceTest):
    def test_select_files_and_folders(self):
        top = self.touch("foo.MP4")
        nested = self.touch("nested/foo.mkv")
        self.touch("foo.MP4.social.mp4")
        self.touch("foo.MP4.av1-3m.mkv")
        self.touch("readme.txt")
        self.touch(".hidden/test.mp4")
        (self.root / "nested" / "loop").symlink_to(self.root, target_is_directory=True)
        self.assertEqual(media.sources([self.root]), [top])
        self.assertEqual(media.sources([self.root, nested, top], recursive=True), [top, nested])

    def test_dry_run_does_not_read_video(self):
        clip = self.touch("- clip.mp4")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["encode", str(clip), "--dry-run"]), 0)
        self.assertIn(str(media.destination(clip, "social")), output.getvalue())
        self.assertFalse(media.destination(clip, "social").exists())


class EncodeTest(WorkspaceTest):
    def setUp(self):
        super().setUp()
        self.source = self.touch("clip.mp4")
        self.target = media.destination(self.source, "av1-3m")
        self.clip = media.Clip({"codec_name": "av1", "width": 64, "height": 64, "pix_fmt": "yuv420p"}, (), 0, 60)

    def test_failed_or_timed_out_file_is_not_published(self):
        def fail(args, *, timeout, cancel):
            self.assertEqual(timeout, 180)
            Path(args[-1]).touch()
            raise media.MediaError("budget exceeded")

        with patch.object(media, "probe", return_value=self.clip), patch.object(media, "run_tool", fail):
            with self.assertRaisesRegex(media.MediaError, "budget exceeded"):
                media.encode(self.source, "av1-3m")
        self.assertEqual(list(self.root.iterdir()), [self.source])
        self.assertEqual(self.source.read_bytes(), b"not a real video")

    def test_publish_never_overwrites_concurrent_result(self):
        def race(args, **kw):
            Path(args[-1]).write_bytes(b"my encode")
            self.target.write_bytes(b"other encode")

        with patch.object(media, "probe", return_value=self.clip), patch.object(media, "run_tool", race):
            with self.assertRaises(FileExistsError):
                media.encode(self.source, "av1-3m")
        self.assertEqual(self.target.read_bytes(), b"other encode")
        self.assertEqual(set(self.root.iterdir()), {self.source, self.target})

    def test_batch_continues_after_bad_file(self):
        other = self.touch("other.mp4")
        with patch.object(media, "encode", side_effect=[media.MediaError("oops"), self.target]):
            self.target.touch()
            statuses = [status for status, *_ in media.batch([self.source, other], "av1-3m")]
        self.assertEqual(statuses, ["error", "ok"])

    def test_process_timeout_and_preexisting_cancellation(self):
        command = [sys.executable, "-c", "import time; time.sleep(20)"]
        with self.assertRaisesRegex(media.MediaError, "Encoding budget exceeded"):
            media.run_tool(command, timeout=0.1)
        cancel = Event()
        cancel.set()
        with self.assertRaises(media.Cancelled):
            media.run_tool(command, cancel=cancel)

    def test_ffmpeg_progress_reads_partial_lines_and_never_regresses(self):
        seen = []

        def fake_tool(args, *, on_poll):
            with open(args[2], "wb", buffering=0) as report:
                report.write(b"out_time_us=N/A\nout_time_us=200000\nout_time_us=5")
                on_poll()
                self.assertEqual(seen, [20])
                report.write(b"00000\nout_time_us=490000\nout_time_us=2000000\n")
            return b"", b""

        with patch.object(media, "run_tool", fake_tool):
            media.run_ffmpeg(["ffmpeg"], duration=1, progress=seen.append)
        self.assertEqual(seen, [20, 50, 99])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg not installed")
class IntegrationTest(WorkspaceTest):
    @classmethod
    def setUpClass(cls):
        cls.encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True)

    def make_video(self):
        source = self.root / "image, test.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=12:d=1",
                        "-f", "lavfi", "-i", "sine=frequency=1000:d=1", "-c:v", "ffv1",
                        "-c:a", "pcm_s16le", str(source)], check=True)
        return source

    def test_social_and_ssim(self):
        if "libx264" not in self.encoders:
            self.skipTest("libx264 not installed")
        source = self.make_video()
        before = source.read_bytes()
        progress = []
        result = media.encode(source, "social", progress=progress.append)
        self.assertTrue(progress)
        clip = media.probe(result)
        self.assertEqual(clip.dimensions, (160, 96))
        self.assertEqual(clip.video["codec_name"], "h264")
        self.assertEqual(clip.audio[0]["codec_name"], "aac")
        progress.clear()
        self.assertEqual(media.measure(source, source, progress=progress.append), media.Ssim(1.0, 12))
        self.assertTrue(progress)
        self.assertGreater(media.measure(source, result).score, 0.9)
        self.assertEqual(source.read_bytes(), before)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["measure", str(source), str(result), "--min-score", "1"]), 3)
        with self.assertRaises(FileExistsError):
            media.encode(source, "social")

    def test_av1_copies_audio(self):
        if "libsvtav1" not in self.encoders:
            self.skipTest("libsvtav1 not installed")
        result = media.encode(self.make_video(), "av1-night")
        self.assertEqual(media.probe(result).video["codec_name"], "av1")
        self.assertEqual(media.probe(result).audio[0]["codec_name"], "pcm_s16le")
        self.assertFalse(any(p.name.startswith(".video-tmp-") for p in self.root.iterdir()))


if __name__ == "__main__":
    unittest.main()
