import curses
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, SimpleQueue
from textwrap import wrap
from threading import Event

from . import analysis, jobs, media


HELP = (
    "Workflow",
    "1. Select a clip or mark several files and folders with Space.",
    "2. Choose a preset (p). Need videos from subfolders? Enable them with r.",
    "3. Press s to encode, v to inspect results and errors.",
    "4. On the original line, choose the same preset: m for SSIM, c for A/B in mpv (a switches the picture).",
    "Outputs are saved next to originals. Originals are never deleted.",
    "",
    "Keys",
    "↑/↓ — select a row / scroll the log.",
    "Enter/→ — open a folder; ←/Backspace — go up.",
    "Space — toggle a mark; u — clear all; f — refresh the list.",
    "p — change preset; +/- — change CRF (lower = higher quality).",
    "a — Analyze the marked set or the current line. Targets are per file.",
    "j — Jobs: ↑↓ select a batch, Enter opens files, a resumes analysis, s encodes ready files.",
    "r — include subfolders at any depth. Off by default.",
    "For example, for Videos/ without r we take Videos/clip.mp4; with r also Videos/Trip/clip.mp4.",
    "s in the browser — encode with the manual CRF, not with Jobs recommendations.",
    "v — open or close the log; Esc — cancel a job outside help; q — quit.",
)


@dataclass
class AnalyzeForm:
    roots: tuple[Path, ...]
    recursive: bool
    values: list[str] = field(default_factory=lambda: ["0.98", ""])
    active: int = 0
    error: str = ""

    def targets(self):
        try:
            return analysis.Targets(*(float(s.replace(",", ".")) if s else None for s in self.values))
        except ValueError as exc:
            raise media.MediaError("Enter a number (for example, 0.98 or 200).") from exc


class Browser:
    def __init__(self, screen, worker):
        self.screen = screen
        self.worker = worker
        self.directory = Path.cwd()
        self.entries = []
        self.marked = {}
        self.index = self.offset = 0
        self.preset = media.DEFAULT_PRESET
        self.crf = media.quality(self.preset, None)
        self.recursive = False
        self.cancel = Event()
        self.task = None
        self.events = SimpleQueue()
        self.log = []
        self.show_log = False
        self.log_offset = 0
        self.show_help = False
        self.help_offset = 0
        self.analyze_form = None
        self.store = None
        self.show_jobs = False
        self.job_batch = None
        self.job_preset = ""
        self.job_rows = []
        self.job_index = 0
        self.job_detail = False
        self.jobs_refresh = 0
        self.message = "Space: toggle a mark."
        self.load(self.directory)

    @property
    def selected(self):
        return self.entries[self.index] if self.entries else None

    def load(self, directory, focus=None):
        try:
            entries = [p for p in directory.iterdir()
                       if media.visible(p) and (p.is_dir() or media.video_candidate(p))]
            entries.sort(key=lambda p: (not p.is_dir(), p.name.casefold(), p.name))
        except OSError as exc:
            self.message = str(exc)
            return
        self.directory, self.entries = directory, entries
        self.index = entries.index(focus) if focus in entries else 0
        self.offset = 0

    def start(self, action, callback):
        self.cancel.clear()
        self.message = f"{action}…"
        self.task = self.worker.submit(callback)

    def encode(self, roots, preset, crf, recursive):
        inputs = media.sources(roots, recursive)
        counts = {"ok": 0, "skip": 0, "error": 0}
        position = name = ""

        def notify(index, total, path):
            nonlocal position, name
            position, name = f"{index}/{total}", path.name
            self.events.put((False, f"{position} · {name}"))

        def advance(percent):
            self.events.put((False, f"{position} · {percent}% · {name}"))

        for status, path, detail in media.batch(inputs, preset, crf, notify, self.cancel, progress=advance):
            counts[status] += 1
            self.events.put((True, f"{status}: {path.name} · {detail}"))
        return f"Done: {counts['ok']} · skipped: {counts['skip']} · errors: {counts['error']} (v: log)"

    def measure(self, path, dest):
        def advance(percent):
            self.events.put((False, f"SSIM · {percent}% · {path.name}"))

        return media.measure(path, dest, self.cancel, progress=advance)

    def create_jobs(self, form, preset, crf, targets):
        batch = self.store.create(form.roots, preset, targets, crf, recursive=form.recursive, cancel=self.cancel)
        self.events.put(("batch", batch))
        return self.run_jobs(batch)

    def run_jobs(self, batch, *, encode=False):
        counts = self.store.run(batch, encode=encode, cancel=self.cancel,
                                status=lambda text: self.events.put((False, text)),
                                log=lambda text: self.events.put((True, text)))
        return jobs.run_summary(batch, counts)

    def open_jobs(self):
        try:
            if self.store is None:
                self.store = jobs.Store()
        except (media.MediaError, OSError) as exc:
            self.message = str(exc)
            return False
        self.show_jobs, self.show_log = True, False
        self.refresh_jobs()
        return True

    def refresh_jobs(self):
        self.jobs_refresh = time.monotonic() + 0.4
        selected = self.job_rows[self.job_index]["id"] if self.job_rows else None
        try:
            if self.job_batch is None:
                rows = self.store.list()
            else:
                batch = self.store.batch(self.job_batch)
                targets = analysis.Targets(batch["min_ssim"], batch["max_mb"])
                self.job_preset = f"{batch['preset']} · {targets}"
                rows = self.store.files(self.job_batch)
        except (media.MediaError, OSError) as exc:
            self.message = str(exc)
            return
        self.job_index = next((i for i, row in enumerate(rows) if row["id"] == selected),
                              min(self.job_index, max(0, len(rows) - 1)))
        self.job_rows = rows

    def switch_jobs(self, batch=None):
        self.job_batch, self.job_index, self.job_detail = batch, 0, False
        self.job_rows = []
        self.jobs_refresh = 0
        if self.show_jobs:
            self.refresh_jobs()

    def tick(self):
        finished = self.task is not None and self.task.done()
        while True:
            try:
                entry, text = self.events.get_nowait()
            except Empty:
                break
            if entry == "batch":
                self.switch_jobs(text)
            elif entry:
                self.log.append(text)
            elif not self.cancel.is_set():
                self.message = text
        if finished:
            try:
                self.message = str(self.task.result())
            except (media.MediaError, OSError) as exc:
                self.message = str(exc)
            self.task = None
            self.jobs_refresh = 0
        if self.show_jobs and time.monotonic() >= self.jobs_refresh:
            self.refresh_jobs()

    def scroll_help(self, step=0):
        h, w = self.screen.getmaxyx()
        lines = [row for text in HELP for row in (wrap(text, max(1, w - 2)) or [""])]
        rows = max(h - 2, 1)
        self.help_offset = max(0, min(self.help_offset + step, len(lines) - rows))
        return lines[self.help_offset:self.help_offset + rows]

    def draw(self):
        screen = self.screen
        h, w = screen.getmaxyx()
        screen.erase()

        def line(y, text, attr=0):
            if 0 <= y < h and w > 2:
                clean = "".join(c if c.isprintable() else " " for c in text)
                try:
                    screen.addnstr(y, 1, clean, w - 2, attr)
                except curses.error:
                    pass

        if self.analyze_form:
            form = self.analyze_form
            label = form.roots[0].name if len(form.roots) == 1 else f"paths: {len(form.roots)}"
            line(0, f"Analyze · {self.preset} · {label}", curses.A_BOLD)
            line(1, f"Targets per file · subfolders: {'yes' if form.recursive else 'no'}")
            for i, label in enumerate(("Min SSIM (0–1)", "Max size (MB)")):
                value = form.values[i] or "—"
                line(3 + i, f"{label}: {value}", curses.A_REVERSE if form.active == i else 0)
            line(5, form.error)
            line(h - 2, "Tab / ↑↓ field · Ctrl+U clear field")
            line(h - 1, "Enter analyze · Esc back")
            screen.refresh()
            return

        if self.show_help:
            line(0, "video · Help", curses.A_BOLD)
            for row, text in enumerate(self.scroll_help(), 1):
                line(row, text)
            line(h - 1, "Esc / ? back · ↑↓ scroll")
            screen.refresh()
            return

        if self.show_jobs:
            self.draw_jobs(line, h, w)
            screen.refresh()
            return

        rows = max(h - 6, 1)
        line(0, f"video  ·  {'Log' if self.show_log else str(self.directory)}", curses.A_BOLD)
        line(1, f"{self.preset} CRF {self.crf} · marks: {len(self.marked)} · "
                f"subfolders: {'yes' if self.recursive else 'no'}")
        if self.show_log:
            for row, text in enumerate(self.log[self.log_offset:self.log_offset + rows], 2):
                line(row, text)
        else:
            self.offset = max(0, min(self.offset, self.index), self.index - rows + 1)
            for i, p in enumerate(self.entries[self.offset:self.offset + rows], self.offset):
                mark = "*" if p in self.marked else " "
                name = p.name + ("/" if p.is_dir() else "")
                line(2 + i - self.offset, f"{mark}  {name}", curses.A_REVERSE if i == self.index else 0)
        line(h - 4, self.message)
        line(h - 3, "↑↓ select · Enter/← folder/back · Space mark · u clear · f refresh")
        line(h - 2, "p preset · +/- CRF · r subfolders · s start · c A/B · m SSIM")
        line(h - 1, "? help · a Analyze · j Jobs · v log · Esc cancel · q quit")
        screen.refresh()

    def draw_jobs(self, line, h, w):
        title = "Jobs" if self.job_batch is None else f"Jobs · batch #{self.job_batch} · {self.job_preset}"
        line(0, f"video · {title}", curses.A_BOLD)
        if not self.job_rows:
            line(1, "No jobs. Press a in the browser to create a batch.")
        elif self.job_detail:
            row = self.job_rows[self.job_index]
            details = [os.fsdecode(row["source"]), jobs.file_label(row), row["detail"]]
            if row["seconds"] is not None:
                details.append(f"Samples: {row['samples']} · {row['seconds']:.1f} s. SSIM over samples.")
            y = 1
            for text in details:
                for part in wrap(text, max(1, w - 2)):
                    if y < h - 4:
                        line(y, part)
                    y += 1
        else:
            rows = max(h - 5, 1)
            offset = max(0, self.job_index - rows + 1)
            for i, row in enumerate(self.job_rows[offset:offset + rows], offset):
                if self.job_batch is None:
                    text = jobs.batch_label(row)
                else:
                    text = f"{Path(os.fsdecode(row['source'])).name} · {jobs.file_label(row)}"
                line(1 + i - offset, text, curses.A_REVERSE if i == self.job_index else 0)
        line(h - 4, self.message)
        line(h - 3, "↑↓ select · Enter open · ← back · j browser · v log")
        line(h - 2, "a resume Analyze · s encode ready files in the selected batch")
        line(h - 1, "Esc stop · ? help · q quit")

    def key(self, key):
        if self.analyze_form:
            self.analyze_key(key)
            return True
        if key == ord("?"):
            self.show_help = not self.show_help
            self.help_offset = 0
            return True
        if self.show_help:
            if key == 27:
                self.show_help = False
            elif key in (curses.KEY_UP, curses.KEY_DOWN):
                self.scroll_help(1 if key == curses.KEY_DOWN else -1)
            return True

        path = self.selected
        if key == ord("q"):
            if not self.task:
                return False
            self.message = "Press Esc to stop the current job."
        elif key == 27 and self.task:
            self.cancel.set()
            self.message = "Cancelling…"
        elif key == ord("j"):
            if self.show_jobs:
                self.show_jobs = False
            else:
                self.open_jobs()
        elif key == ord("v"):
            self.show_jobs = False
            self.show_log = not self.show_log
            self.log_offset = max(len(self.log) - max(self.screen.getmaxyx()[0] - 6, 1), 0)
        elif self.show_jobs:
            self.jobs_key(key)
        elif key in (curses.KEY_UP, curses.KEY_DOWN):
            step = 1 if key == curses.KEY_DOWN else -1
            if self.show_log:
                self.log_offset = max(0, min(self.log_offset + step, len(self.log) - 1))
            else:
                self.index = max(0, min(self.index + step, len(self.entries) - 1))
        elif not self.show_log:
            self.browser_key(key, path)
        return True

    def jobs_key(self, key):
        if key in (curses.KEY_LEFT, 27):
            if self.job_detail:
                self.job_detail = False
            elif self.job_batch is not None:
                self.switch_jobs()
            else:
                self.show_jobs = False
        elif self.job_rows:
            row = self.job_rows[self.job_index]
            if key in (curses.KEY_UP, curses.KEY_DOWN):
                self.job_index = max(0, min(self.job_index + (1 if key == curses.KEY_DOWN else -1), len(self.job_rows) - 1))
            elif key in (curses.KEY_ENTER, 10, 13):
                if self.job_batch is None:
                    self.switch_jobs(row["id"])
                else:
                    self.job_detail = not self.job_detail
            elif not self.task and key in (ord("a"), ord("s")):
                batch = self.job_batch if self.job_batch is not None else row["id"]
                encode = key == ord("s")
                self.switch_jobs(batch)
                self.log.clear()
                self.start("Jobs", lambda: self.run_jobs(batch, encode=encode))

    def analyze_key(self, key):
        form = self.analyze_form
        if key == 27:
            self.analyze_form = None
        elif key in (9, curses.KEY_UP, curses.KEY_DOWN):
            form.active = 1 - form.active
        elif key in (21, curses.KEY_BACKSPACE, 127, 8):
            form.values[form.active] = "" if key == 21 else form.values[form.active][:-1]
            form.error = ""
        elif key in (curses.KEY_ENTER, 10, 13):
            try:
                targets = form.targets()
            except media.MediaError as exc:
                form.error = str(exc)
                return
            if not self.open_jobs():
                form.error = self.message
                return
            preset, crf = self.preset, self.crf
            self.analyze_form = None
            self.switch_jobs()
            self.log.clear()
            self.start("Analyze", lambda: self.create_jobs(form, preset, crf, targets))
        elif 0 <= key < 128 and chr(key) in "0123456789.," and len(form.values[form.active]) < 12:
            form.values[form.active] += chr(key)
            form.error = ""

    def browser_key(self, key, path):
        if key in (curses.KEY_ENTER, ord("\n"), curses.KEY_RIGHT) and path and path.is_dir():
            self.load(path)
        elif key in (curses.KEY_LEFT, curses.KEY_BACKSPACE, 127):
            self.load(self.directory.parent, self.directory)
        elif key == ord(" ") and path:
            if path in self.marked:
                del self.marked[path]
            else:
                self.marked[path] = None
        elif key == ord("u"):
            self.marked.clear()
        elif key == ord("f"):
            self.load(self.directory, path)
        elif key == ord("p"):
            names = list(media.PRESETS)
            self.preset = names[(names.index(self.preset) + 1) % len(names)]
            self.crf = media.quality(self.preset, None)
        elif key in (ord("+"), ord("-"), ord("=")):
            crf = self.crf + (-1 if key == ord("-") else 1)
            try:
                self.crf = media.quality(self.preset, crf)
            except media.MediaError as exc:
                self.message = str(exc)
        elif key == ord("r"):
            self.recursive = not self.recursive
        elif not self.task and key == ord("a") and (path or self.marked):
            self.analyze_form = AnalyzeForm(tuple(self.marked) or (path,), self.recursive)
        elif not self.task and key == ord("s") and (path or self.marked):
            roots = list(self.marked) or [path]
            preset, crf, recursive = self.preset, self.crf, self.recursive
            self.log.clear()
            self.start("Preparing batch", lambda: self.encode(roots, preset, crf, recursive))
        elif not self.task and key in (ord("c"), ord("m")) and path and not path.is_dir():
            dest = media.destination(path, self.preset)
            if key == ord("c"):
                def review():
                    media.compare(path, dest, self.cancel)
                    return "A/B closed."
                self.start("mpv: a switches A/B", review)
            else:
                self.start("Measuring SSIM", lambda: self.measure(path, dest))


def run():
    def session(screen):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        screen.keypad(True)
        screen.timeout(100)
        with ThreadPoolExecutor(max_workers=1) as worker:
            browser = Browser(screen, worker)
            try:
                while True:
                    browser.tick()
                    browser.draw()
                    if not browser.key(screen.getch()):
                        break
            finally:
                browser.cancel.set()

    try:
        curses.wrapper(session)
    except curses.error as exc:
        raise media.MediaError(f"Could not start TUI: {exc}") from exc
