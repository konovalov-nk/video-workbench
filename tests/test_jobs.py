import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from video_workbench import analysis, jobs, media


class JobsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = jobs.Store(self.root / "state" / "jobs.sqlite3")
        self.media_dir = self.root / "media"
        self.media_dir.mkdir()
        self.source = self.media_dir / "a.mp4"
        self.source.touch()

    def create(self, **kwargs):
        return self.store.create([self.media_dir], "social", analysis.Targets(0.98, 200), **kwargs)

    def test_recursive_snapshot_keeps_per_file_recommendations_and_preset(self):
        nested = self.media_dir / "sub" / "b.mp4"
        nested.parent.mkdir()
        nested.touch()
        (self.media_dir / "a.mp4.social.mp4").touch()
        self.assertEqual(len(self.store.files(self.create())), 1)
        batch = self.create(recursive=True)
        (self.media_dir / "later.mp4").touch()

        def analyze(path, preset, targets, initial, cancel, *, status, on_trial):
            self.assertEqual((preset, targets), ("social", analysis.Targets(0.98, 200)))
            trial = analysis.Trial(28 if path == self.source else 31, 123, 0.981)
            on_trial(trial)
            return analysis.Report(3, 12, trial)

        with patch.object(analysis, "analyze", analyze):
            self.assertEqual(self.store.run(batch), {"ready": 2})
        self.store = jobs.Store(self.store.path)
        self.assertEqual(self.store.list()[0]["ready"], 2)
        self.assertEqual(json.loads(self.store.files(batch)[0]["trials"])[0]["crf"], 28)

        def encode(path, preset, crf, cancel, **kw):
            output = media.destination(path, preset)
            if output.exists():
                raise FileExistsError(output)
            output.write_bytes(b"compressed")
            return output

        with patch.object(media, "encode", side_effect=encode) as do_encode:
            self.assertEqual(self.store.run(batch, encode=True), {"skip": 1, "done": 1})
            self.assertEqual([c.args[:3] for c in do_encode.call_args_list],
                             [(self.source, "social", 28), (nested, "social", 31)])
            self.assertEqual(self.store.run(batch, encode=True), {})
        self.assertEqual(self.store.files(batch)[1]["encoded_bytes"], len(b"compressed"))

    def test_no_match_and_changed_input_are_not_encoded(self):
        second = self.media_dir / "b.mp4"
        second.touch()
        batch = self.create()
        reports = [analysis.Report(3, 12, analysis.Trial(28, 123, 0.981)), analysis.Report(3, 12, None)]
        with patch.object(analysis, "analyze", side_effect=reports):
            self.assertEqual(self.store.run(batch), {"ready": 1, "no-match": 1})
        self.source.write_bytes(b"changed")
        with patch.object(media, "encode") as encode:
            self.assertEqual(self.store.run(batch, encode=True), {"stale": 1})
            encode.assert_not_called()

    def test_interruption_restores_waiting_state_and_lock_serializes_runners(self):
        batch = self.create()
        with patch.object(analysis, "analyze", side_effect=media.Cancelled("cancel")):
            with self.assertRaises(media.Cancelled):
                self.store.run(batch)
        row = self.store.files(batch)[0]
        self.assertEqual(row["state"], "todo")
        with self.store.lock() as held:
            self.assertTrue(held)
            self.store.update(row["id"], "analyzing")
            other = jobs.Store(self.store.path)
            self.assertEqual(other.files(batch)[0]["state"], "analyzing")
            with self.assertRaisesRegex(media.MediaError, "в другом процессе"):
                other.run(batch)
        self.assertEqual(jobs.Store(self.store.path).files(batch)[0]["state"], "todo")

    def test_changed_preset_requires_new_analysis(self):
        batch = self.create()
        with patch.dict(media.PRESETS, {"social": replace(media.PRESETS["social"], speed="fast")}):
            with self.assertRaisesRegex(media.MediaError, "Настройки пресета изменились"):
                self.store.run(batch)

    def test_xdg_path(self):
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(self.root)}):
            self.assertEqual(jobs.data_path(), self.root / "video-workbench" / "jobs.sqlite3")
        with patch.dict(os.environ, {"XDG_DATA_HOME": "relative"}):
            self.assertEqual(jobs.data_path(), Path.home() / ".local/share/video-workbench/jobs.sqlite3")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg not installed")
class JobsIntegrationTest(unittest.TestCase):
    def test_analyze_and_encode_from_separate_processes(self):
        encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True)
        if "libx264" not in encoders:
            self.skipTest("libx264 not installed")
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "clips" / "nested"
            folder.mkdir(parents=True)
            source = folder / "clip.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=12:d=1",
                            "-c:v", "libx264", str(source)], check=True)
            before = source.read_bytes()
            env = dict(os.environ, XDG_DATA_HOME=str(Path(temp) / "data"))

            def invoke(*args):
                return subprocess.check_output([sys.executable, "-m", "video_workbench", "jobs", *args], env=env, text=True)

            self.assertIn("ждёт сжатия: 1", invoke("analyze", str(folder.parent), "-r", "--min-ssim", "0.95"))
            output = media.destination(source, "social")
            self.assertFalse(output.exists())
            self.assertIn("CRF", invoke("list", "1"))
            self.assertIn("готово: 1", invoke("encode", "1"))
            self.assertTrue(output.exists())
            self.assertIn("факт", invoke("list", "1"))
            self.assertEqual(source.read_bytes(), before)
