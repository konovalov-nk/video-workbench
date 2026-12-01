# SVT-AV1 10-bit benchmark on phone 4K60

First 6.016 s of a local file, 3840×2160, about 60 fps (VFR), HEVC 8-bit SDR, 41.11 Mbit/s without audio. FFmpeg 9.0.2, SVT-AV1 4.2.0, AMD Ryzen 9 9950X3D (28 CPUs visible in the environment). Encoding used 10-bit for comparison with the table; the resulting 10-bit does not restore detail from the 8-bit original. The CLI preserves source bit depth by default.

Savings are `1 − result size / source video size`, without audio. SSIM is the FFmpeg average over 348 matched frames out of 349 source frames; the original was converted to the same bit depth for measurement. Time is one run including decode and write, without SSIM. This sample was not visually reviewed.

| SVT preset / CRF | Mbit/s | Savings | SSIM | Encode 6 s |
|---|---:|---:|---:|---:|
| P10 → P9 / 28 | 9.58 | 76.7% | 0.9878 | 7.5 s |
| P8 / 24 | 14.66 | 64.3% | 0.9896 | 8.3 s |
| P6 / 25 | 12.21 | 70.3% | 0.9897 | 11.3 s |
| P4 / 26 | 9.94 | 75.8% | 0.9894 | 15.0 s |
| P2 / 26 | 11.58 | 71.8% | 0.9899 | 63.9 s |
| P4 / 20 | 19.03 | 53.7% | 0.9910 | 15.5 s |
| P6 / 22 | 17.15 | 58.3% | 0.9906 | 11.6 s |
| P6 / 30 | 7.19 | 82.5% | 0.9886 | 10.7 s |
| P6 / 34 | 4.64 | 88.7% | 0.9878 | 10.4 s |

- On this sample **P4 / CRF 26** is a balance candidate: almost the same average SSIM as P6 / CRF 25, with a smaller size. This is not a comparison at strictly equal quality. P2 / CRF 26 took 4.3× longer than P4 / CRF 26 and produced a file 17% larger, not smaller.
- SVT 4.2.0 lowered the requested P10 to P9 for 4K in Random Access mode. Speed and even the effective preset must be checked on the version in use.
- A size ↔ SSIM curve can be built for a specific file, for example from four CRF points at a fixed P6. A "visually indistinguishable" line cannot be derived from these measurements: a high average SSIM can hide banding, smeared text, lost grain and defects in individual frames.
- Six seconds do not confirm limits for clips a minute or longer. Before changing defaults, we need minute-long samples with motion, noise, dark gradients and text, plus A/B and a per-frame distribution (SSIMULACRA2 where available). See `video-huy`.

## Reproducing one measurement

In a separate temporary directory with the source at `$input`:

```bash
ffmpeg -i "$input" -t 6 -map 0:v:0 -an -c:v copy source.mp4
time ffmpeg -i source.mp4 -map 0:v:0 -an -c:v libsvtav1 -preset 4 -crf 26 \
  -pix_fmt yuv420p10le -fps_mode:v passthrough -enc_time_base:v demux p4-crf26.mkv
ffmpeg -i source.mp4 -i p4-crf26.mkv \
  -filter_complex '[0:v]format=yuv420p10le,settb=AVTB,setpts=PTS-STARTPTS[a];[1:v]settb=AVTB,setpts=PTS-STARTPTS[b];[a][b]ssim=stats_file=frames.log:shortest=1:repeatlast=0:ts_sync_mode=nearest[v]' \
  -map '[v]' -fps_mode passthrough -f null -
```
