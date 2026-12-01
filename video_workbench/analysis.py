import math
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import media


@dataclass(frozen=True)
class Targets:
    min_ssim: float | None = None
    max_mb: float | None = None

    def __post_init__(self):
        if self.min_ssim is None and self.max_mb is None:
            raise media.MediaError("Укажи минимум SSIM, максимум МБ или оба ограничения.")
        if self.min_ssim is not None and not 0 <= self.min_ssim <= 1:
            raise media.MediaError("Порог SSIM должен быть от 0 до 1.")
        if self.max_mb is not None and (not math.isfinite(self.max_mb) or self.max_mb <= 0):
            raise media.MediaError("Максимум МБ должен быть положительным числом.")

    def __str__(self):
        limits = []
        if self.min_ssim is not None:
            limits.append(f"SSIM ≥ {self.min_ssim:g}")
        if self.max_mb is not None:
            limits.append(f"≤ {self.max_mb:g} МБ")
        return " · ".join(limits)


@dataclass(frozen=True)
class Trial:
    crf: int
    size_mb: float
    score: float

    def __str__(self):
        return f"CRF {self.crf} · ~{self.size_mb:.3g} МБ · SSIM ≥ {self.score:.6f} на отрезках"


@dataclass(frozen=True)
class Report:
    samples: int
    seconds: float
    recommended: Trial | None


def sample_segments(duration):
    if duration <= 4:
        return [None]  # No seeking or trimming if the entire clip is already short.
    if duration < 8:
        return [((duration - 4) / 2, 4)]
    length = min(4, duration / 3)
    gap = duration - 3 * length
    return [(i * length + gap * fraction, length) for i, fraction in enumerate((0.15, 0.5, 0.85))]


def search(low, high, initial_crf, targets, evaluate):
    """Use approximate CRF monotonicity to choose probes; only recommend a measured point."""
    def rank(trial):
        if targets.min_ssim is not None:
            return trial.size_mb, -trial.score
        return -trial.score, trial.size_mb

    best = None
    crf = initial_crf
    while low <= high:
        trial = evaluate(crf)
        quality_ok = targets.min_ssim is None or trial.score >= targets.min_ssim
        size_ok = targets.max_mb is None or trial.size_mb <= targets.max_mb
        if quality_ok and size_ok and (best is None or rank(trial) < rank(best)):
            best = trial
        if targets.min_ssim is not None:
            try_higher = quality_ok
        else:
            try_higher = not size_ok
        if try_higher:
            low = crf + 1
        else:
            high = crf - 1
        crf = (low + high) // 2
    return best


def analyze(source, slug, targets, crf=None, cancel=None, *, status=None, on_trial=None):
    source = Path(source).expanduser().absolute()
    if source.is_symlink():
        raise media.MediaError(f"Симлинк не поддерживается: {source}")
    clip = media.probe(source, cancel)
    initial_crf = media.quality(slug, crf)
    segments = sample_segments(clip.duration)
    sampled = sum(s[1] if s is not None else clip.duration for s in segments)
    extension = media.PRESETS[slug].extension

    def evaluate(crf):
        scores = []
        size = 0
        for i, segment in enumerate(segments, 1):
            media.require_active(cancel)
            duration = clip.duration if segment is None else segment[1]
            label = f"Analyze · CRF {crf} · отрезок {i}/{len(segments)}"
            if status is not None:
                status(f"{label} · сжатие")
            args = media.encoding_args(source, clip, slug, crf, segment=segment)
            media.run_tool([*args, str(output)], cancel=cancel)
            if status is not None:
                status(f"{label} · SSIM")
            metric = media.measure_video(source, output, duration=duration, cancel=cancel, segment=segment)
            scores.append(metric.score)
            size += output.stat().st_size
            output.unlink()
        trial = Trial(crf, (size / 1_000_000) * (clip.duration / sampled), min(scores))
        if on_trial is not None:
            on_trial(trial)
        return trial

    with tempfile.TemporaryDirectory(prefix="video-analyze-") as temp:
        output = Path(temp) / f"sample.{extension}"
        recommended = search(*media.crf_bounds(slug), initial_crf, targets, evaluate)
    return Report(len(segments), sampled, recommended)
