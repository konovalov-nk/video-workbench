import curses
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import Mock, patch

from video_workbench.tui import Browser


class BrowserTest(unittest.TestCase):
    def setUp(self):
        self.screen = Mock()
        self.screen.getmaxyx.return_value = (24, 100)
        self.browser = Browser(self.screen, Mock())

    def draw(self):
        self.screen.addnstr.reset_mock()
        self.browser.draw()
        return [call.args[2] for call in self.screen.addnstr.call_args_list]

    def test_help_shows_workflow_and_returns_to_log(self):
        self.assertTrue(any("? справка" in text for text in self.draw()))
        self.browser.key(ord("v"))
        self.browser.key(ord("?"))
        help_text = "\n".join(self.draw())
        self.assertIn("Как работать", help_text)
        self.assertIn("Клавиши", help_text)
        self.assertTrue(self.browser.key(ord("q")))
        self.browser.key(ord("?"))
        self.assertIn("video  ·  Журнал", self.draw())

    def test_escape_closes_help_without_cancelling_a_running_task(self):
        self.browser.task = Future()
        self.browser.key(ord("?"))
        self.browser.key(ord("p"))
        self.browser.key(27)
        self.assertFalse(self.browser.show_help)
        self.assertFalse(self.browser.cancel.is_set())
        self.assertEqual(self.browser.preset, "social")
        self.browser.key(27)
        self.assertTrue(self.browser.cancel.is_set())

    def test_narrow_help_wraps_and_scrolls(self):
        self.screen.getmaxyx.return_value = (8, 32)
        self.browser.key(ord("?"))
        first_page = self.draw()
        self.assertTrue(all(len(line) <= 30 for line in first_page))
        for _ in range(100):
            self.browser.key(curses.KEY_DOWN)
        self.assertNotEqual(first_page, self.draw())
        for _ in range(100):
            self.browser.key(curses.KEY_UP)
        self.assertEqual(first_page, self.draw())

    def test_encode_progress_keeps_batch_position_and_final_status(self):
        self.browser.task = Future()
        clip = Path("long name.mkv")

        def batch(inputs, preset, crf, notify, cancel, *, progress):
            notify(2, 3, clip)
            progress(42)
            self.browser.tick()
            self.assertIn("2/3 · 42% · long name.mkv", self.draw())
            yield "ok", clip, "saved"

        with patch("video_workbench.tui.media.sources", return_value=[clip]), \
             patch("video_workbench.tui.media.batch", batch):
            result = self.browser.encode([clip], "social", None, False)
        self.browser.task.set_result(result)
        self.browser.tick()
        self.assertIn("Готово: 1", self.browser.message)
        self.assertEqual(self.browser.log, ["ok: long name.mkv · saved"])

    def test_analyze_form_starts_job_with_selected_preset_and_size(self):
        clip = Path("clip.mp4")
        self.browser.entries = [clip]
        self.browser.key(ord("p"))
        self.browser.key(ord("a"))
        self.assertIn("Макс. размер (МБ): —", self.draw())
        self.browser.key(-1)  # curses timeout
        self.browser.key(21)  # Ctrl+U clears default SSIM
        self.browser.key(10)
        self.assertIn("Укажи минимум SSIM", self.browser.analyze_form.error)
        self.browser.key(9)
        for key in "200":
            self.browser.key(ord(key))
        self.browser.store = Mock()
        self.browser.store.list.return_value = []
        self.browser.key(10)
        self.assertIsNone(self.browser.analyze_form)
        callback = self.browser.worker.submit.call_args.args[0]
        with patch.object(self.browser, "create_jobs") as analyze:
            callback()
        form, preset, crf, targets = analyze.call_args.args
        self.assertEqual((form.roots, preset, crf), ((clip,), "av1-10m", 25))
        self.assertEqual((targets.min_ssim, targets.max_mb), (None, 200))

    def test_jobs_starts_selected_batch_not_browser_preset(self):
        store = self.browser.store = Mock()
        store.list.return_value = [{"id": 8}, {"id": 2}]
        store.batch.return_value = {"preset": "av1-night", "min_ssim": 0.98, "max_mb": None}
        store.files.return_value = []
        self.browser.key(ord("j"))
        self.browser.key(ord("?"))
        self.assertIn("video · Справка", self.draw())
        self.browser.key(ord("?"))
        self.browser.key(curses.KEY_DOWN)
        self.browser.key(ord("s"))
        callback = self.browser.worker.submit.call_args.args[0]
        with patch.object(self.browser, "run_jobs") as run:
            callback()
        run.assert_called_once_with(2, encode=True)
        self.assertEqual(self.browser.preset, "social")
