import json
import math
import os
import re
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path


class MediaError(Exception):
    pass


class Cancelled(MediaError):
    pass


class SourceChanged(MediaError):
    pass


def source_stamp(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise SourceChanged(f"Источник больше не обычный файл: {path}")
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def check_source(path, expected):
    try:
        matches = source_stamp(path) == expected
    except FileNotFoundError:
        matches = False
    if not matches:
        raise SourceChanged("Исходник изменился или исчез. Запусти Analyze заново.")


@dataclass(frozen=True)
class Preset:
    codec: str
    extension: str
    speed: str
    crf: int
    max_crf: int
    budget_ratio: int | None = None


PRESETS = {
    "social": Preset("libx264", "mp4", "slow", 19, 51),
    "av1-10m": Preset("libsvtav1", "mkv", "8", 25, 63, 10),
    "av1-3m": Preset("libsvtav1", "mkv", "10", 28, 63, 3),
    "av1-night": Preset("libsvtav1", "mkv", "4", 20, 63),
}
DEFAULT_PRESET = "social"
VIDEO_SUFFIXES = {
    ".mp4", ".m4v", ".mkv", ".mov", ".webm", ".avi", ".wmv", ".flv",
    ".mpg", ".mpeg", ".ts", ".mts", ".m2ts", ".3gp", ".ogv",
}


def visible(path):
    return not path.name.startswith(".") and not path.is_symlink()


def video_candidate(path):
    name = path.name.lower()
    return (path.suffix.lower() in VIDEO_SUFFIXES and
            not any(name.endswith(f".{slug}.{p.extension}") for slug, p in PRESETS.items()) and
            path.is_file())


def sources(paths, recursive=False, *, cancel=None):
    found = {}

    def scan(directory):
        for path in sorted(directory.iterdir()):
            require_active(cancel)
            if not visible(path):
                continue
            if recursive and path.is_dir():
                yield from scan(path)
            elif video_candidate(path):
                yield path

    for argument in paths:
        require_active(cancel)
        path = Path(argument).expanduser().absolute()
        if path.is_symlink():
            raise MediaError(f"Симлинк не поддерживается: {path}")
        path = path.resolve()
        if path.is_dir():
            found.update(dict.fromkeys(scan(path)))
        elif path.is_file():
            found[path] = None
        else:
            raise MediaError(f"Не файл и не папка: {path}")
    if not found:
        raise MediaError("Не найдено видео для сжатия.")
    return list(found)


def destination(source, slug):
    source = Path(source)
    return source.with_name(f"{source.name}.{slug}.{PRESETS[slug].extension}")


def require_active(cancel):
    if cancel is not None and cancel.is_set():
        raise Cancelled("Отменено; уже готовые результаты сохранены.")


def run_tool(args, *, cancel=None, timeout=None, stdout=subprocess.PIPE, on_poll=None):
    require_active(cancel)
    started = time.monotonic()
    try:
        child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=stdout,
                                 stderr=subprocess.PIPE)
    except FileNotFoundError as exc:
        raise MediaError(f"Не найдена команда {args[0]}.") from exc
    with child:
        try:
            while True:
                require_active(cancel)
                delay = 0.2
                if timeout is not None:
                    remaining = timeout - (time.monotonic() - started)
                    if remaining <= 0:
                        raise MediaError(f"Превышен бюджет кодирования ({timeout:.2f} с).")
                    delay = min(delay, remaining)
                try:
                    out, err = child.communicate(timeout=delay)
                    break
                except subprocess.TimeoutExpired:
                    if on_poll is not None:
                        on_poll()
        except BaseException:
            child.kill()
            child.wait()
            raise
    if child.returncode:
        reason = (err or out or b"").decode(errors="replace").strip()
        raise MediaError(f"{args[0]} (код {child.returncode}): {reason[-2000:]}")
    return out, err


def run_ffmpeg(args, *, duration, progress, **kwargs):
    if progress is None:
        return run_tool(args, **kwargs)

    # Keep FFmpeg's progress separate from the SSIM frame stats on stdout.
    with tempfile.NamedTemporaryFile(mode="rb") as report:
        previous = -1

        def update():
            nonlocal previous
            while True:
                offset = report.tell()
                line = report.readline()
                if not line.endswith(b"\n"):
                    report.seek(offset)  # Retry if FFmpeg has written only part of the line.
                    return
                key, _, value = line.partition(b"=")
                if key != b"out_time_us":
                    continue
                try:
                    seconds = int(value) / 1_000_000
                except ValueError:
                    continue
                percent = int(min(99, max(0, seconds / duration) * 100))
                if percent > previous:
                    progress(percent)
                    previous = percent

        result = run_tool([args[0], "-progress", report.name, *args[1:]], on_poll=update, **kwargs)
        update()
        return result


def positive_seconds(*values):
    for value in values:
        try:
            seconds = float(value)
        except (ValueError, TypeError):
            continue
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    raise MediaError("Не удалось определить длительность видео.")


@dataclass(frozen=True)
class Clip:
    video: dict
    audio: tuple
    other: int
    duration: float

    @property
    def dimensions(self):
        return self.video["width"], self.video["height"]


def probe(path, cancel=None):
    path = Path(path).expanduser().absolute()
    if not path.is_file():
        raise MediaError(f"Не найден файл: {path}")
    output, _ = run_tool(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                          "-show_format", "-show_streams", "-of", "json", str(path)], cancel=cancel)
    try:
        data = json.loads(output)
    except ValueError as exc:
        raise MediaError(f"Некорректный ответ ffprobe: {path}") from exc
    streams = data.get("streams", [])
    videos = [s for s in streams if s["codec_type"] == "video"
              and not s.get("disposition", {}).get("attached_pic")]
    if len(videos) != 1 or not (videos[0].get("width") and videos[0].get("height")):
        raise MediaError(f"Нужна ровно одна обычная видеодорожка: {path}")
    audio = tuple(s for s in streams if s["codec_type"] == "audio")
    duration = positive_seconds(videos[0].get("duration"), data.get("format", {}).get("duration"))
    return Clip(videos[0], audio, len(streams) - 1 - len(audio), duration)


def require_sdr(clip):
    video = clip.video
    if video.get("color_transfer") in ("smpte2084", "arib-std-b67") or any(
        "dovi" in item.get("side_data_type", "").lower()
        for item in video.get("side_data_list", [])
    ):
        raise MediaError("HDR / Dolby Vision в этом режиме не поддерживаются.")
    if video.get("field_order") not in (None, "unknown", "progressive"):
        raise MediaError("Чересстрочное видео не поддерживается.")
    if video.get("tags", {}).get("rotate") not in (None, "0") or any(
        item.get("side_data_type") == "Display Matrix" for item in video.get("side_data_list", [])
    ):
        raise MediaError("Видео с матрицей поворота/отражения не поддерживается.")


def quality(slug, crf):
    preset = PRESETS[slug]
    if crf is None:
        return preset.crf
    low, high = crf_bounds(slug)
    if not low <= crf <= high:
        raise MediaError(f"CRF для {slug}: от {low} до {high}.")
    return crf


def crf_bounds(slug):
    preset = PRESETS[slug]
    # SVT-AV1 treats 0 as auto rather than a constant-rate-factor override.
    return (1 if preset.codec == "libsvtav1" else 0), preset.max_crf


def encoding_args(source, clip, slug, crf, *, segment=None):
    require_sdr(clip)
    if clip.other:
        raise MediaError("Дополнительные дорожки (субтитры, обложки, данные) не поддерживаются.")
    pix_fmt = clip.video.get("pix_fmt")
    if pix_fmt not in ("yuv420p", "yuv420p10le") or (slug == "social" and pix_fmt != "yuv420p"):
        raise MediaError(f"Неподдерживаемый формат пикселей для {slug}: {pix_fmt}.")

    preset = PRESETS[slug]
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-n",
               "-protocol_whitelist", "file", "-noautorotate"]
    if segment is not None:
        start, duration = segment
        command += ["-ss", f"{start:.6f}"]
    command += ["-i", str(source)]
    if segment is not None:
        command += ["-ss", "0", "-t", f"{duration:.6f}", "-copypriorss:a", "0"]
    command += ["-map", "0", "-map_metadata", "0", "-map_chapters", "-1" if segment is not None else "0",
                "-c:v", preset.codec, "-preset", preset.speed, "-crf", str(crf), "-pix_fmt", pix_fmt,
                "-fps_mode:v", "passthrough", "-enc_time_base:v", "demux", "-c:a", "copy"]
    if slug == "social":
        for index, audio in enumerate(clip.audio):
            if audio.get("codec_name") != "aac" or audio.get("profile") != "LC":
                command += [f"-c:a:{index}", "aac", f"-b:a:{index}", "192k"]
        command += ["-movflags", "+faststart"]
    return command


def encode(source, slug, crf=None, cancel=None, *, progress=None, expected_stamp=None):
    source = Path(source).expanduser().absolute()
    preset = PRESETS[slug]
    crf = quality(slug, crf)
    target = destination(source, slug)
    if os.path.lexists(target):
        raise FileExistsError(target)
    if source.is_symlink():
        raise MediaError(f"Симлинк не поддерживается: {source}")
    if expected_stamp is not None:
        check_source(source, expected_stamp)
    clip = probe(source, cancel)
    command = encoding_args(source, clip, slug, crf)

    budget = None if preset.budget_ratio is None else clip.duration * preset.budget_ratio
    with tempfile.TemporaryDirectory(prefix=".video-tmp-", dir=target.parent) as temp:
        staged = Path(temp) / ("encode." + preset.extension)
        run_ffmpeg([*command, str(staged)], duration=clip.duration, progress=progress,
                   cancel=cancel, timeout=budget)
        result = probe(staged, cancel)
        expected_codec = "h264" if slug == "social" else "av1"
        if (result.video.get("codec_name") != expected_codec or result.dimensions != clip.dimensions
                or len(result.audio) != len(clip.audio)):
            raise MediaError("Проверка результата не прошла; итоговый файл не опубликован.")
        require_active(cancel)
        if expected_stamp is not None:
            check_source(source, expected_stamp)
        os.link(staged, target)  # Atomic, fails if another process has created the destination.
    return target


def batch(inputs, slug, crf=None, notify=lambda index, total, path: None, cancel=None, *, progress=None):
    quality(slug, crf)
    for index, path in enumerate(inputs, 1):
        require_active(cancel)
        notify(index, len(inputs), path)
        try:
            output = encode(path, slug, crf, cancel, progress=progress)
            ratio = output.stat().st_size / max(path.stat().st_size, 1)
        except FileExistsError:
            yield "skip", path, f"выход уже существует: {destination(path, slug)}"
        except Cancelled:
            raise
        except (MediaError, OSError) as exc:
            yield "error", path, str(exc)
        else:
            yield "ok", path, f"{output} ({ratio:.1%} от оригинала)"


def paired(original, result, cancel=None):
    paths = [Path(p).expanduser().absolute() for p in (original, result)]
    a, b = [probe(p, cancel) for p in paths]
    for clip in (a, b):
        require_sdr(clip)
        if clip.other:
            raise MediaError("Для сравнения нужны файлы с видео и необязательным аудио.")
    if a.dimensions != b.dimensions or abs(a.duration - b.duration) > 0.1:
        raise MediaError("Для сравнения нужны одинаковое разрешение и длительность (±0.1 с).")
    if a.video.get("pix_fmt") != b.video.get("pix_fmt"):
        raise MediaError("Для сравнения нужен одинаковый формат пикселей.")
    for field in ("sample_aspect_ratio", "color_range", "color_primaries", "color_transfer", "color_space"):
        first, second = a.video.get(field), b.video.get(field)
        if first not in (None, "unknown", "N/A") and second not in (None, "unknown", "N/A") and first != second:
            raise MediaError(f"Несовпадающий параметр видео: {field} ({first} / {second}).")
    return paths, a, b


@dataclass(frozen=True)
class Ssim:
    score: float
    compared_frames: int

    def __str__(self):
        return f"SSIM: {self.score:.6f} · сопоставлено кадров: {self.compared_frames}"


def measure(original, result, cancel=None, *, progress=None):
    paths, a, b = paired(original, result, cancel)
    return measure_video(*paths, duration=min(a.duration, b.duration), cancel=cancel, progress=progress)


def measure_video(original, result, *, duration, cancel=None, progress=None, segment=None):
    with tempfile.TemporaryFile() as frames:
        args = ["ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-xerror"]
        if segment is not None:
            start, length = segment
            args += ["-ss", f"{start:.6f}", "-t", f"{length:.6f}"]
        args += ["-protocol_whitelist", "file", "-i", str(original),
                 "-protocol_whitelist", "file", "-i", str(result), "-filter_complex",
                 "[0:v]settb=AVTB,setpts=PTS-STARTPTS[a];[1:v]settb=AVTB,setpts=PTS-STARTPTS[b];"
                 "[a][b]ssim=stats_file=-:shortest=1:repeatlast=0:ts_sync_mode=nearest[v]",
                 "-map", "[v]", "-fps_mode", "passthrough", "-f", "null", "-"]
        _, log = run_ffmpeg(args, duration=duration, progress=progress,
                            cancel=cancel, stdout=frames)
        frames.seek(0)
        count = sum(line.startswith(b"n:") for line in frames)
    match = re.search(rb"\[Parsed_ssim_\d+ @ [^\]]+\] SSIM .*?All:(-?[0-9]+(?:\.[0-9]+)?)", log)
    if not match or not count:
        raise MediaError("SSIM не вернул результат для этой пары.")
    return Ssim(float(match[1]), count)


def compare(original, result, cancel=None):
    paths, a, _ = paired(original, result, cancel)
    width, height = a.dimensions
    if a.video.get("pix_fmt") not in ("yuv420p", "yuv420p10le") or width % 2:
        raise MediaError("A/B поддерживает YUV 4:2:0 (8 или 10 бит) с чётной шириной.")
    assets = Path(__file__).resolve().parent
    args = ["mpv", "--no-config", "--no-autoload-files", "--msg-level=all=error", "--no-resume-playback",
            "--sid=no", "--aid=1" if a.audio else "--no-audio", "--video-rotate=no",
            f"--external-file={paths[1]}", "--lavfi-complex=[vid1][vid2]hstack=shortest=1[vo]",
            "--vo=gpu-next", f"--video-crop={width}x{height}+0+0",
            f"--glsl-shader={assets / 'compare.glsl'}", f"--script={assets / 'compare.lua'}", "--", str(paths[0])]
    run_tool(args, cancel=cancel)
