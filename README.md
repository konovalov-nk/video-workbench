# video-workbench

CLI and terminal browser for local video compression and comparison. Originals are never modified or deleted.

## Install

Linux, Python 3.10+, FFmpeg/FFprobe with `libx264` and `libsvtav1`; for review, a current mpv with `gpu-next` and Lua (tested on 0.41).

Install without `sudo` from the repository root:

```bash
uv tool install .
video                         # TUI in the current folder
```

Or directly from GitHub: `uv tool install git+https://github.com/konovalov-nk/video-workbench`.

`uv` installs the command into `$XDG_BIN_HOME`, which defaults to `~/.local/bin` unless `UV_TOOL_BIN_DIR` is set. Check the exact directory with `uv tool dir --bin`. If it is not on `PATH`, run `uv tool update-shell` and open a new terminal.

Update from a checkout with `uv tool install --reinstall .`. Uninstall with `uv tool uninstall video-workbench`.

Without installing, from the repository root: `python -m video_workbench` with the same arguments.

## CLI

```bash
video presets
video encode clip.mp4 -p social
video encode ./incoming -r -p av1-3m --dry-run
video encode ./incoming -r -p av1-10m --crf 24
video analyze clip.mp4 -p av1-10m --min-ssim 0.98 --max-mb 200
video measure clip.mp4 clip.mp4.social.mp4 --min-score 0.98
video compare clip.mp4 clip.mp4.social.mp4
```

`compare`: `a` switches A (original) and B (result) in the same window and on the same timeline, including while paused. Audio comes from the original. `measure` prints SSIM and the number of matched frames; if SSIM is below `--min-score`, it exits with code `3`. This is not SSIMULACRA2 and does not check audio.

| Preset | Output | Purpose |
|---|---|---|
| `social` (default) | H.264 + AAC in MP4 | High quality and compatibility without AV1. The service may still re-encode the file or apply its own limits. |
| `av1-10m` | AV1 + source audio in MKV | CPU, at most 10 minutes of encoding per minute of video. |
| `av1-3m` | AV1 + source audio in MKV | CPU, at most 3 minutes of encoding per minute of video. |
| `av1-night` | AV1 + source audio in MKV | CPU, no limit, higher default quality. |

Lower `--crf` means higher quality within one codec. A smaller file is not guaranteed: the output reports the result size as a percentage of the original. When the AV1 budget is exceeded, no finished file appears; resolution and frame rate are not reduced to save time.

`analyze` runs trial encodes: up to three four-second samples per CRF candidate. You can set only `--min-ssim`, only `--max-mb` (1 MB = 1,000,000 bytes), or both limits. It uses the same encoder and effort as the preset and changes only CRF. For SSIM it takes the worst average across samples; the size with audio is estimated from the sample. With an SSIM threshold it recommends the smallest passing candidate; with only a size limit it recommends the best SSIM within the limit. This is not a guarantee for the whole file: after `encode --crf …`, check the actual size and run `measure`. If no tested candidate meets the targets, `analyze` exits with code `3`.

By default only videos directly in the selected folder are used. With `-r`, all subfolders are searched too. Output is saved next to the original and is never overwritten. To re-encode with a different CRF in the same preset, move the previous result first. Currently supported inputs have one regular SDR video stream in YUV 4:2:0 (8-bit; 10-bit also for AV1) plus audio; explicit HDR, rotation matrices, subtitles and other extra streams are rejected.

## TUI

Press `?` to open a short workflow and key reference. `Esc` or `?` closes help without interrupting the current job.

During encoding the bottom line shows the file number in the batch and an approximate percentage for the current file; during SSIM measurement it shows comparison progress. The percentage is based on processed video time, not on time remaining.

### Analyze and Jobs

1. Choose a preset with `p`, select a clip or folder (mark several paths with `Space`). Enable `r` for subfolders.
2. Press `a` (Analyze). Set a minimum SSIM, a maximum size **per file**, or both. `Tab` switches fields, `Ctrl+U` clears one, `Enter` creates a batch and starts analysis.
3. `j` (Jobs) shows batches and their statuses. `Enter` opens a batch or file details, `←` goes back. `s` in Jobs encodes the selected batch's ready files **sequentially, each with its saved CRF and the batch preset**. `s` in the regular browser still uses the manual CRF.

Jobs stores trial results, recommendations and statuses in `$XDG_DATA_HOME/video-workbench/jobs.sqlite3` (default `~/.local/share/video-workbench/jobs.sqlite3`). `Esc` interrupts the current pass; after a restart, resume analysis with `a` in Jobs and encoding with `s`. Files without a recommendation, with errors, or whose original changed after analysis are not encoded from a stale recommendation; create a new batch to retry after an error. A finished output is never overwritten. Jobs reports the actual size after encoding, but estimated targets still need verification on the full file.

The same from the CLI:

```bash
video jobs analyze ./incoming -r -p av1-10m --min-ssim 0.98 --max-mb 200
video jobs list          # batch numbers
video jobs list 1        # per-file statuses and recommendations
video jobs resume 1      # continue unfinished Analyze work
video jobs encode 1      # encode the batch's ready files
```

| Keys | Action |
|---|---|
| `↑` / `↓`, `Enter` / `←` | Select, open a folder / go back |
| `Space`, `u` | Mark a file or folder, clear all marks |
| `p`, `+` / `-`, `r` | Change preset, adjust CRF, toggle subfolder search |
| `a`, `j` | Batch Analyze and the persistent Jobs queue |
| `s`, `v`, `Esc` | Encode marked items (or the current line), log, cancel the job |
| `c`, `m` | A/B in mpv or SSIM for the current clip and the selected preset's result |
| `f`, `q` | Refresh the list, quit |

## Specs and tests

Product specs live in Coherence (`SPEC-CLI`, `SPEC-TUI`). The repository keeps their [JSONL export](.coherence/exports/video-specs.jsonl); [technical notes](docs/technical/implementation.md) cover implementation details. SSIMULACRA2 and confirmed deletion are described in the specs but are not implemented in this version.

In a new local checkout with a working Dolt server, import the snapshot into an empty dev catalog:

```bash
coherence-bootstrap project init --slug video
coherence-bootstrap migrate
coherence-bootstrap db import-jsonl --env dev --in .coherence/exports/video-specs.jsonl --confirm
```

Tests do not use videos from the working folder: `python -m unittest discover -s tests`.
