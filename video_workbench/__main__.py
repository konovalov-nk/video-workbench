import argparse
import math
import os
import sys

from . import analysis, jobs, media


def parser():
    root = argparse.ArgumentParser(prog="video", description="Локальное сжатие и сравнение видео.")
    commands = root.add_subparsers(dest="command")
    commands.add_parser("tui", help="открыть браузер текущей папки (по умолчанию)")
    commands.add_parser("presets", help="показать пресеты кодирования")
    encode = commands.add_parser("encode", help="сжать файлы или папки без удаления оригиналов")
    encode.add_argument("paths", nargs="+", metavar="ПУТЬ")
    encode.add_argument("-p", "--preset", choices=media.PRESETS, default=media.DEFAULT_PRESET)
    encode.add_argument("--crf", type=int, help="переопределить качество (ниже — выше качество)")
    encode.add_argument("-r", "--recursive", action="store_true", help="искать видео и в подпапках на любой глубине")
    encode.add_argument("-n", "--dry-run", action="store_true", help="показать пары без кодирования")
    measure = commands.add_parser("measure", help="измерить SSIM пары файлов")
    measure.add_argument("original")
    measure.add_argument("result")
    measure.add_argument("--min-score", type=float, help="вернуть код 3, если SSIM ниже порога")
    analyze = commands.add_parser("analyze", help="оценить размер и SSIM на коротких отрезках")
    analyze.add_argument("source")
    analyze.add_argument("-p", "--preset", choices=media.PRESETS, default=media.DEFAULT_PRESET)
    analyze.add_argument("--min-ssim", type=float, help="минимальный SSIM на каждом отрезке")
    analyze.add_argument("--max-mb", type=float, help="максимальный расчётный размер в МБ (10⁶ байт)")
    queue = commands.add_parser("jobs", help="пакетный Analyze и сохранённая очередь")
    actions = queue.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="список пакетов или файлы указанного пакета")
    listing.add_argument("batch", type=int, nargs="?")
    prepare = actions.add_parser("analyze", help="создать пакет и запустить анализ")
    prepare.add_argument("paths", nargs="+", metavar="ПУТЬ")
    prepare.add_argument("-r", "--recursive", action="store_true", help="включать подпапки")
    prepare.add_argument("-p", "--preset", choices=media.PRESETS, default=media.DEFAULT_PRESET)
    prepare.add_argument("--min-ssim", type=float)
    prepare.add_argument("--max-mb", type=float, help="лимит МБ на файл, не на весь пакет")
    resume = actions.add_parser("resume", help="продолжить анализ пакета")
    resume.add_argument("batch", type=int)
    run = actions.add_parser("encode", help="сжать готовые файлы пакета по сохранённым CRF")
    run.add_argument("batch", type=int)
    compare = commands.add_parser("compare", help="открыть пару в mpv; a переключает A/B")
    compare.add_argument("original")
    compare.add_argument("result")
    return root


def queue_command(args):
    targets = analysis.Targets(args.min_ssim, args.max_mb) if args.action == "analyze" else None
    store = jobs.Store()
    if args.action == "list":
        if args.batch is None:
            for batch in store.list():
                print(f"{jobs.batch_label(batch)} · {os.fsdecode(batch['label'])}")
        else:
            batch = store.batch(args.batch)
            limits = analysis.Targets(batch["min_ssim"], batch["max_mb"])
            print(f"#{args.batch} · {batch['preset']} · {limits}")
            for row in store.files(args.batch):
                detail = row["detail"] if row["state"] in jobs.PROBLEMS else ""
                print(f"{jobs.file_label(row)} · {os.fsdecode(row['source'])}" + (f" · {detail}" if detail else ""))
        return 0

    batch = args.batch if targets is None else store.create(args.paths, args.preset, targets, recursive=args.recursive)
    if targets is not None:
        print(f"Создан пакет #{batch} · {args.preset} · {targets} на файл", flush=True)
    counts = store.run(batch, encode=args.action == "encode", log=lambda text: print(text, flush=True))
    print(jobs.run_summary(batch, counts))
    if counts["error"] or counts["stale"]:
        return 1
    return 3 if counts["no-match"] else 0


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command in (None, "tui"):
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                raise media.MediaError("Для TUI нужен интерактивный терминал. См. video --help.")
            from .tui import run
            run()
        elif args.command == "presets":
            for name, preset in media.PRESETS.items():
                budget = f"{preset.budget_ratio} мин/мин видео" if preset.budget_ratio else "без лимита"
                print(f"{name:12} {preset.codec:10} CRF {preset.crf:2}  {preset.extension:4} {budget}")
        elif args.command == "encode":
            media.quality(args.preset, args.crf)
            inputs = media.sources(args.paths, args.recursive)
            if args.dry_run:
                for path in inputs:
                    print(f"{path} -> {media.destination(path, args.preset)}")
            else:
                failed = False
                for status, path, detail in media.batch(inputs, args.preset, args.crf):
                    print(f"{status}: {path}: {detail}", flush=True)
                    failed |= status == "error"
                return int(failed)
        elif args.command == "measure":
            if args.min_score is not None and (not math.isfinite(args.min_score)
                                                or not 0 <= args.min_score <= 1):
                raise media.MediaError("Порог SSIM должен быть от 0 до 1.")
            result = media.measure(args.original, args.result)
            print(result)
            if args.min_score is not None:
                passed = result.score >= args.min_score
                print(f"Порог {args.min_score:g}: {'пройден' if passed else 'не пройден'}")
                return 0 if passed else 3
        elif args.command == "analyze":
            targets = analysis.Targets(args.min_ssim, args.max_mb)
            print(f"{args.preset} · {targets} · размер и SSIM по выборке, не гарантия", flush=True)
            report = analysis.analyze(args.source, args.preset, targets,
                                      on_trial=lambda trial: print(trial, flush=True))
            print(f"Выборка: {report.samples} отр., {report.seconds:.1f} с суммарно.")
            if report.recommended is None:
                print("В проверенных вариантах подходящий CRF не найден.")
                return 3
            print(f"Рекомендация: {report.recommended}")
        elif args.command == "jobs":
            return queue_command(args)
        else:
            media.compare(args.original, args.result)
    except (media.MediaError, OSError) as exc:
        print(f"video: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
