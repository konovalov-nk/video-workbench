import fcntl
import json
import os
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from . import analysis, media


LABELS = {
    "todo": "ждёт анализа", "analyzing": "анализ", "ready": "ждёт сжатия",
    "encoding": "сжатие", "done": "готово", "no-match": "нет CRF",
    "error": "ошибка", "stale": "исходник изменён", "skip": "выход уже есть",
}
PROBLEMS = frozenset({"no-match", "error", "stale"})

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY, label BLOB NOT NULL, preset TEXT NOT NULL, profile TEXT NOT NULL,
    initial_crf INTEGER NOT NULL, min_ssim REAL, max_mb REAL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL REFERENCES batches(id), source BLOB NOT NULL,
    state TEXT NOT NULL DEFAULT 'todo', stamp TEXT, crf INTEGER, size_mb REAL, ssim REAL,
    samples INTEGER, seconds REAL, trials TEXT, encoded_bytes INTEGER, detail TEXT NOT NULL DEFAULT '',
    UNIQUE(batch_id, source)
);
"""


def data_path():
    base = Path(os.environ.get("XDG_DATA_HOME") or ".")
    if not base.is_absolute():
        base = Path.home() / ".local" / "share"
    return base / "video-workbench" / "jobs.sqlite3"


def profile(preset):
    return json.dumps(asdict(media.PRESETS[preset]), sort_keys=True)


def file_label(row):
    summary = LABELS[row["state"]]
    if row["crf"] is not None:
        summary += f" · CRF {row['crf']} ~{row['size_mb']:.3g} МБ SSIM {row['ssim']:.6f}"
    if row["encoded_bytes"] is not None:
        summary += f" · факт {row['encoded_bytes'] / 1e6:.3g} МБ"
    return summary


def batch_label(row):
    label = Path(os.fsdecode(row["label"]))
    return (f"#{row['id']} {row['preset']} · {label.name or str(label)} · "
            f"анализ {row['todo']} · сжать {row['ready']} · в работе {row['running']} · "
            f"готово {row['done']}/{row['total']} · пропуск {row['skipped']} · проблемы {row['problems']}")


class Store:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else data_path()
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self.db() as conn:
            conn.executescript(SCHEMA)
        with self.lock() as acquired:
            if acquired:
                self.recover()

    @contextmanager
    def db(self):
        try:
            with closing(sqlite3.connect(self.path, timeout=1)) as conn, conn:
                conn.row_factory = sqlite3.Row
                yield conn
        except sqlite3.Error as exc:
            raise media.MediaError(f"Jobs: {exc}") from exc

    @contextmanager
    def lock(self):
        # A separate lock survives commits and is released by the OS if the runner dies.
        with self.path.with_suffix(".lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def recover(self):
        with self.db() as conn:
            conn.execute("""UPDATE jobs SET state = CASE state WHEN 'analyzing' THEN 'todo' ELSE 'ready' END,
                            detail = 'Прервано. Можно продолжить.' WHERE state IN ('analyzing', 'encoding')""")

    def create(self, roots, preset, targets, crf=None, *, recursive=False, cancel=None):
        inputs = media.sources(roots, recursive, cancel=cancel)
        media.require_active(cancel)
        label = Path(roots[0]).expanduser().absolute() if len(roots) == 1 else f"Пакет: {len(roots)} путей"
        with self.db() as conn:
            batch_id = conn.execute(
                "INSERT INTO batches(label, preset, profile, initial_crf, min_ssim, max_mb) VALUES (?, ?, ?, ?, ?, ?)",
                (os.fsencode(label), preset, profile(preset), media.quality(preset, crf),
                 targets.min_ssim, targets.max_mb),
            ).lastrowid
            conn.executemany("INSERT INTO jobs(batch_id, source) VALUES (?, ?)",
                             ((batch_id, os.fsencode(source)) for source in inputs))
        return batch_id

    def list(self):
        with self.db() as conn:
            return conn.execute("""
                SELECT batches.*, count(*) AS total, sum(state = 'todo') AS todo,
                       sum(state IN ('analyzing', 'encoding')) AS running, sum(state = 'ready') AS ready,
                       sum(state = 'done') AS done, sum(state = 'skip') AS skipped,
                       sum(state IN ('no-match', 'error', 'stale')) AS problems
                FROM batches JOIN jobs ON batches.id = jobs.batch_id GROUP BY batches.id ORDER BY batches.id DESC
            """).fetchall()

    def batch(self, batch_id):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
        if row is None:
            raise media.MediaError(f"Нет пакета #{batch_id}.")
        return row

    def files(self, batch_id):
        with self.db() as conn:
            return conn.execute("SELECT * FROM jobs WHERE batch_id = ? ORDER BY id", (batch_id,)).fetchall()

    def update(self, job_id, state, detail="", *, result=None, trial=None, trials=(), stamp=None, encoded=None):
        with self.db() as conn:
            if result is not None:
                conn.execute("""UPDATE jobs SET state=?, detail=?, stamp=?, crf=?, size_mb=?, ssim=?,
                                 samples=?, seconds=?, trials=? WHERE id=?""",
                             (state, detail, stamp, trial.crf if trial else None, trial.size_mb if trial else None,
                              trial.score if trial else None, result.samples, result.seconds,
                              json.dumps([asdict(t) for t in trials]), job_id))
            else:
                conn.execute("UPDATE jobs SET state=?, detail=?, encoded_bytes=? WHERE id=?",
                             (state, detail, encoded, job_id))

    def run(self, batch_id, *, encode=False, cancel=None, status=lambda text: None,
            log=lambda text: None):
        counts = Counter()
        with self.lock() as acquired:
            if not acquired:
                raise media.MediaError("Jobs уже выполняется в другом процессе.")
            self.recover()
            batch = self.batch(batch_id)
            preset = batch["preset"]
            if preset not in media.PRESETS or batch["profile"] != profile(preset):
                raise media.MediaError("Настройки пресета изменились. Создай новый пакет Analyze.")
            targets = analysis.Targets(batch["min_ssim"], batch["max_mb"])
            waiting, running = ("ready", "encoding") if encode else ("todo", "analyzing")
            queue = [row for row in self.files(batch_id) if row["state"] == waiting]
            for i, row in enumerate(queue, 1):
                media.require_active(cancel)
                path = Path(os.fsdecode(row["source"]))
                ident = row["id"]
                prefix = f"#{batch_id} · {i}/{len(queue)}"
                self.update(ident, running)
                try:
                    status(f"{prefix} · {path.name}")
                    if encode:
                        media.check_source(path, row["stamp"])
                        output = media.encode(path, preset, row["crf"], cancel, expected_stamp=row["stamp"],
                                              progress=lambda p: status(f"{prefix} · {p}% · {path.name}"))
                        size = output.stat().st_size
                        state, detail = "done", f"{output} · {size / 1e6:.3g} МБ"
                        self.update(ident, state, detail, encoded=size)
                    else:
                        stamp = media.source_stamp(path)
                        trials = []

                        def trial_done(trial):
                            trials.append(trial)
                            log(f"{path.name} · {trial}")

                        result = analysis.analyze(path, preset, targets, batch["initial_crf"], cancel,
                                                  status=lambda s: status(f"{prefix} · {s} · {path.name}"),
                                                  on_trial=trial_done)
                        media.check_source(path, stamp)
                        trial = result.recommended
                        state = "ready" if trial is not None else "no-match"
                        detail = str(trial) if trial is not None else "Ни один проверенный CRF не подошёл."
                        self.update(ident, state, detail, result=result, trial=trial, trials=trials, stamp=stamp)
                except (media.Cancelled, KeyboardInterrupt):
                    self.update(ident, waiting, "Прервано. Можно продолжить.")
                    raise
                except FileExistsError as exc:
                    state = "skip" if encode else "error"
                    detail = f"Выход уже существует: {media.destination(path, preset)}" if encode else str(exc)
                    self.update(ident, state, detail)
                except (OSError, media.MediaError) as exc:
                    state = "stale" if isinstance(exc, media.SourceChanged) else "error"
                    detail = str(exc)
                    self.update(ident, state, detail)
                counts[state] += 1
                log(f"{LABELS[state]} · {path.name} · {detail}")
        return counts


def run_summary(batch_id, counts):
    if not counts:
        return f"#{batch_id}: нет ожидающих задач этого типа."
    return f"#{batch_id}: " + " · ".join(f"{LABELS[state]}: {n}" for state, n in counts.items())
