import argparse
import math
import os
import sys

from . import analysis, jobs, media


def parser():
    root = argparse.ArgumentParser(prog="video", description="Local video compression and comparison.")
    commands = root.add_subparsers(dest="command")
    commands.add_parser("tui", help="open the current folder browser (default)")
    commands.add_parser("presets", help="show encoding presets")
    encode = commands.add_parser("encode", help="compress files or folders without deleting originals")
    encode.add_argument("paths", nargs="+", metavar="PATH")
    encode.add_argument("-p", "--preset", choices=media.PRESETS, default=media.DEFAULT_PRESET)
    encode.add_argument("--crf", type=int, help="override quality (lower is better)")
    encode.add_argument("-r", "--recursive", action="store_true", help="include videos in subfolders at any depth")
    encode.add_argument("-n", "--dry-run", action="store_true", help="show input/output pairs without encoding")
    measure = commands.add_parser("measure", help="measure SSIM for a pair of files")
    measure.add_argument("original")
    measure.add_argument("result")
    measure.add_argument("--min-score", type=float, help="exit 3 if SSIM is below the threshold")
    analyze = commands.add_parser("analyze", help="estimate size and SSIM on short samples")
    analyze.add_argument("source")
    analyze.add_argument("-p", "--preset", choices=media.PRESETS, default=media.DEFAULT_PRESET)
    analyze.add_argument("--min-ssim", type=float, help="minimum SSIM on every sample")
    analyze.add_argument("--max-mb", type=float, help="maximum estimated size in MB (10⁶ bytes)")
    queue = commands.add_parser("jobs", help="batch Analyze and a persistent queue")
    actions = queue.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="list batches or files in a batch")
    listing.add_argument("batch", type=int, nargs="?")
    prepare = actions.add_parser("analyze", help="create a batch and start analysis")
    prepare.add_argument("paths", nargs="+", metavar="PATH")
    prepare.add_argument("-r", "--recursive", action="store_true", help="include subfolders")
    prepare.add_argument("-p", "--preset", choices=media.PRESETS, default=media.DEFAULT_PRESET)
    prepare.add_argument("--min-ssim", type=float)
    prepare.add_argument("--max-mb", type=float, help="MB limit per file, not per batch")
    resume = actions.add_parser("resume", help="resume analysis for a batch")
    resume.add_argument("batch", type=int)
    run = actions.add_parser("encode", help="encode ready files using saved CRFs")
    run.add_argument("batch", type=int)
    compare = commands.add_parser("compare", help="open a pair in mpv; a switches A/B")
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
        print(f"Created batch #{batch} · {args.preset} · {targets} per file", flush=True)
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
                raise media.MediaError("TUI requires an interactive terminal. See video --help.")
            from .tui import run
            run()
        elif args.command == "presets":
            for name, preset in media.PRESETS.items():
                budget = f"{preset.budget_ratio} min per min of video" if preset.budget_ratio else "no limit"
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
                raise media.MediaError("SSIM threshold must be between 0 and 1.")
            result = media.measure(args.original, args.result)
            print(result)
            if args.min_score is not None:
                passed = result.score >= args.min_score
                print(f"Threshold {args.min_score:g}: {'passed' if passed else 'not passed'}")
                return 0 if passed else 3
        elif args.command == "analyze":
            targets = analysis.Targets(args.min_ssim, args.max_mb)
            print(f"{args.preset} · {targets} · size and SSIM from samples, not a guarantee", flush=True)
            report = analysis.analyze(args.source, args.preset, targets,
                                      on_trial=lambda trial: print(trial, flush=True))
            print(f"Samples: {report.samples}, {report.seconds:.1f} s total.")
            if report.recommended is None:
                print("No tested CRF met the targets.")
                return 3
            print(f"Recommendation: {report.recommended}")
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
