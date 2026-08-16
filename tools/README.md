# Ken Burns slideshow builder

Turns a folder of photos into a Ken Burns style video — slow pans, gentle
zooms, crossfades — sized for Instagram and paced to land inside a target
duration.

```bash
python3 tools/ken_burns.py ~/photos --date 2026-08-15 -o out/reel.mp4
```

## Setup

```bash
sudo apt-get install -y ffmpeg
pip install Pillow pillow-heif      # pillow-heif adds iPhone HEIC support
```

## What it does

- **Orders photos by capture time** from EXIF, so the clip follows the day.
- **Rotates photos upright** using the EXIF orientation flag — without this,
  phone photos come out sideways.
- **Filters by date** with `--date`, so a folder holding more than one day
  still yields just the day you want.
- **Paces automatically.** It picks the per-photo hold so the finished video
  lands inside `--min-seconds`/`--max-seconds`, and warns when the photo count
  makes that pacing awkward.
- **Picks a motion per photo:**
  - *Pan* when the photo is wider or taller than the frame — the frame slides
    across it, so the whole photo is seen rather than cropped away.
  - *Zoom* when the photo is already close to frame aspect and there is nothing
    to pan across — a slow push in or out carries it instead.

Motion is rendered at 2× the output size and scaled down. `crop` and `zoompan`
both round to whole pixels, and that rounding is what makes a naive Ken Burns
render look like it is vibrating.

## Options

| Flag | Default | Notes |
| --- | --- | --- |
| `--aspect` | `9:16` | `9:16` reel, `4:5` feed, `1:1` square, `16:9` |
| `--date` | all | `YYYY-MM-DD`, matched against EXIF capture date |
| `--target-seconds` | `60` | aim point for total length |
| `--min-seconds` / `--max-seconds` | `45` / `75` | allowed window |
| `--transition` | `1.0` | crossfade seconds |
| `--max-photos` | all | cap the count to slow the pacing down |
| `--fps` | `30` | |
| `--dry-run` | | print the ffmpeg command instead of rendering |

Output is H.264 / yuv420p with `+faststart`, no audio — add music in the
Instagram app, where the track is licensed and won't get muted.

## Pacing

Total length is `n * hold - (n - 1) * transition`. With the default 3–9s hold,
roughly **6 to 37 photos** fit a 45–75s video. Fewer than 6 and each photo has
to be held long enough to drag; more than 37 and the cuts get frantic.

## Rendering time

Roughly 3–4 minutes for a 60s 1080×1920 render from 12 photos. The 2×
supersampling is most of that cost.
