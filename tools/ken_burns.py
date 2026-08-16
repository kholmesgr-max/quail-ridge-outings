#!/usr/bin/env python3
"""Build a Ken Burns style slideshow video from a folder of photos.

Made for social posts: pick a folder, get a vertical (or square) clip with
slow pans, gentle zooms and crossfades, timed to land inside a target window.

    python3 tools/ken_burns.py ~/photos --date 2026-08-15 -o out/reel.mp4

Photos are ordered by capture time (EXIF), rotated upright, and paced so the
finished video lands between --min-seconds and --max-seconds.

Requires: ffmpeg, Pillow. pillow-heif is optional and adds iPhone HEIC support.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

try:  # iPhone photos arrive as HEIC unless the phone was set to "Most Compatible"
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_OK = True
except ImportError:
    HEIF_OK = False

SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".heif"}

ASPECTS = {
    "9:16": (1080, 1920),  # reel / story
    "4:5": (1080, 1350),  # feed post
    "1:1": (1080, 1080),  # square
    "16:9": (1920, 1080),  # landscape
}

# Work at 2x the output so pan/zoom lands on half-pixels instead of whole ones.
# zoompan and crop both round to integers, and that rounding is what makes a
# naive Ken Burns render look like it is vibrating.
SUPERSAMPLE = 2

# How far a pan has to travel before it reads as movement rather than drift.
MIN_PAN_FRACTION = 0.10

ZOOM_MAX = 1.18

# Seconds per photo that still feel like a slideshow rather than a stall or a
# strobe. Outside this range the render still runs, but it gets a warning.
COMFY_HOLD = (3.0, 9.0)

# Viewport anchors for zoom clips, as (x, y) fractions of the available slack.
ANCHORS = [(0.50, 0.34), (0.34, 0.52), (0.66, 0.48), (0.50, 0.66), (0.42, 0.42)]


@dataclass
class Photo:
    src: Path
    work: Path
    width: int
    height: int
    taken: dt.datetime


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def capture_time(img: Image.Image, path: Path) -> dt.datetime:
    """EXIF capture time, falling back to file mtime."""
    try:
        exif = img.getexif()
        # 36867 DateTimeOriginal, 36868 DateTimeDigitized, 306 DateTime
        for tag in (36867, 36868, 306):
            raw = exif.get(tag)
            if not raw:
                ifd = exif.get_ifd(0x8769)  # ExifIFD holds DateTimeOriginal
                raw = ifd.get(tag) if ifd else None
            if raw:
                return dt.datetime.strptime(str(raw).strip(), "%Y:%m:%d %H:%M:%S")
    except (OSError, ValueError, KeyError):
        pass
    return dt.datetime.fromtimestamp(path.stat().st_mtime)


def prepare(paths: list[Path], workdir: Path, date: dt.date | None, long_edge: int) -> list[Photo]:
    """Rotate upright, convert to JPEG, filter by capture date, sort chronologically."""
    workdir.mkdir(parents=True, exist_ok=True)
    photos: list[Photo] = []
    skipped_date = 0

    for path in paths:
        try:
            with Image.open(path) as img:
                taken = capture_time(img, path)
                if date is not None and taken.date() != date:
                    skipped_date += 1
                    continue
                img = ImageOps.exif_transpose(img)  # honour the orientation flag
                if img.mode != "RGB":
                    img = img.convert("RGB")
                if max(img.size) > long_edge:
                    img.thumbnail((long_edge, long_edge), Image.LANCZOS)
                out = workdir / f"{len(photos):03d}.jpg"
                img.save(out, "JPEG", quality=95, subsampling=0)
                photos.append(Photo(path, out, img.width, img.height, taken))
        except Exception as exc:  # a single unreadable file should not sink the render
            log(f"  skipping {path.name}: {exc}")

    if skipped_date:
        log(f"  {skipped_date} photo(s) outside {date}, skipped")

    photos.sort(key=lambda p: p.taken)
    # Re-stamp filenames so ffmpeg input order matches chronological order.
    for i, photo in enumerate(photos):
        renamed = workdir / f"s{i:03d}.jpg"
        photo.work.rename(renamed)
        photo.work = renamed
    return photos


def pace(count: int, target: float, lo: float, hi: float, xfade: float) -> tuple[float, float]:
    """Pick per-photo hold time so total duration lands in [lo, hi].

    Total for n clips crossfading by t is n*hold - (n-1)*t.
    """
    if count == 1:
        hold = min(max(target, lo), hi)
        return hold, hold

    def total(hold: float) -> float:
        return count * hold - (count - 1) * xfade

    hold = (target + (count - 1) * xfade) / count
    hold = min(max(hold, COMFY_HOLD[0]), COMFY_HOLD[1])

    # Honour the duration window even if that pushes the hold outside the
    # comfortable range; main() warns when it has to.
    if total(hold) > hi:
        hold = (hi + (count - 1) * xfade) / count
    elif total(hold) < lo:
        hold = (lo + (count - 1) * xfade) / count
    return hold, total(hold)


def smoothstep(u: str) -> str:
    """Ease-in-out over an ffmpeg expression that runs 0..1."""
    return f"(3*({u})*({u})-2*({u})*({u})*({u}))"


def clip_filter(photo: Photo, idx: int, hold: float, out_w: int, out_h: int, fps: int) -> tuple[str, bool]:
    """Filter chain for one photo. Returns (chain, needs_loop_input).

    Two motions, chosen by shape:

    * Pan  - the photo is wider (or taller) than the frame, so the frame slides
      across it and the whole photo gets seen. Uses `crop` with a moving window.
    * Zoom - the photo is close to frame aspect, so there is nothing to pan
      across; a slow push in or out carries it instead. Uses `zoompan`.

    A pan cannot also zoom here: zoompan's viewport always inherits the input's
    aspect ratio, so panning across a wide photo in a 9:16 frame has to be done
    with crop, which holds a fixed window size.
    """
    cw, ch = out_w * SUPERSAMPLE, out_h * SUPERSAMPLE
    frame_ar = out_w / out_h
    img_ar = photo.width / photo.height

    if img_ar > frame_ar:  # wider than frame: fill height, slack across the width
        sh = ch
        sw = max(cw, round(photo.width * ch / photo.height))
        travel, horizontal = sw - cw, True
    else:  # taller than frame: fill width, slack down the height
        sw = cw
        sh = max(ch, round(photo.height * cw / photo.width))
        travel, horizontal = sh - ch, False

    span = cw if horizontal else ch
    tail = f"scale={out_w}:{out_h}:flags=lanczos,setsar=1,fps={fps},setpts=PTS-STARTPTS,format=yuv420p"

    if travel >= span * MIN_PAN_FRACTION:
        # Alternate direction so consecutive photos do not all drift the same way.
        start, end = (0.0, 1.0) if idx % 2 == 0 else (1.0, 0.0)
        p = smoothstep(f"clip(t/{hold:.4f}\\,0\\,1)")
        moving = f"({travel}*({start}+({end - start})*{p}))"
        x = moving if horizontal else f"{(sw - cw) // 2}"
        y = f"{(sh - ch) // 2}" if horizontal else moving
        chain = (
            f"scale={sw}:{sh}:flags=lanczos,"
            f"crop={cw}:{ch}:x='{x}':y='{y}',"
            f"{tail}"
        )
        return chain, True

    frames = max(2, round(hold * fps))
    u = f"clip(on/{frames - 1}\\,0\\,1)"
    p = smoothstep(u)
    zoom_in = idx % 2 == 0
    z = (
        f"(1+{ZOOM_MAX - 1:.4f}*{p})" if zoom_in else f"({ZOOM_MAX:.4f}-{ZOOM_MAX - 1:.4f}*{p})"
    )
    fx0, fy0 = ANCHORS[idx % len(ANCHORS)]
    fx1, fy1 = ANCHORS[(idx + 2) % len(ANCHORS)]
    fx = f"({fx0}+{fx1 - fx0:.4f}*{p})"
    fy = f"({fy0}+{fy1 - fy0:.4f}*{p})"
    chain = (
        f"scale={cw}:{ch}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={cw}:{ch},"
        f"zoompan=z='{z}':x='(iw-iw/zoom)*{fx}':y='(ih-ih/zoom)*{fy}'"
        f":d={frames}:s={cw}x{ch}:fps={fps},"
        f"{tail}"
    )
    return chain, False


def build_graph(photos: list[Photo], hold: float, xfade: float, out_w: int, out_h: int,
                fps: int, total: float) -> tuple[str, list[bool]]:
    chains, loops = [], []
    for i, photo in enumerate(photos):
        chain, needs_loop = clip_filter(photo, i, hold, out_w, out_h, fps)
        chains.append(f"[{i}:v]{chain}[v{i}]")
        loops.append(needs_loop)

    parts = list(chains)
    last = "v0"
    for k in range(1, len(photos)):
        offset = k * (hold - xfade)
        label = f"x{k}"
        parts.append(
            f"[{last}][v{k}]xfade=transition=fade:duration={xfade:.4f}:offset={offset:.4f}[{label}]"
        )
        last = label

    fade_out = max(0.0, total - 0.9)
    parts.append(f"[{last}]fade=t=in:st=0:d=0.7,fade=t=out:st={fade_out:.4f}:d=0.9[vout]")
    return ";".join(parts), loops


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=width,height,r_frame_rate,codec_name",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    return json.loads(out.stdout)


def main() -> int:
    ap = argparse.ArgumentParser(description="Ken Burns slideshow builder")
    ap.add_argument("photos", type=Path, help="folder of photos")
    ap.add_argument("-o", "--output", type=Path, default=Path("out/reel.mp4"))
    ap.add_argument("--date", help="only use photos taken on this date (YYYY-MM-DD)")
    ap.add_argument("--aspect", choices=sorted(ASPECTS), default="9:16")
    ap.add_argument("--target-seconds", type=float, default=60.0)
    ap.add_argument("--min-seconds", type=float, default=45.0)
    ap.add_argument("--max-seconds", type=float, default=75.0)
    ap.add_argument("--transition", type=float, default=1.0, help="crossfade seconds")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--max-photos", type=int, default=0, help="0 = use all")
    ap.add_argument("--long-edge", type=int, default=4200, help="downscale source above this")
    ap.add_argument("--workdir", type=Path, default=None)
    ap.add_argument("--keep-workdir", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not shutil.which("ffmpeg"):
        log("ffmpeg not found on PATH")
        return 1
    if not args.photos.is_dir():
        log(f"not a folder: {args.photos}")
        return 1

    date = dt.date.fromisoformat(args.date) if args.date else None
    paths = sorted(p for p in args.photos.rglob("*") if p.suffix.lower() in SUFFIXES)
    if not paths:
        log(f"no photos found under {args.photos}")
        return 1
    if any(p.suffix.lower() in {".heic", ".heif"} for p in paths) and not HEIF_OK:
        log("HEIC photos found but pillow-heif is not installed: pip install pillow-heif")
        return 1

    workdir = args.workdir or args.output.parent / ".kenburns-work"
    if workdir.exists():
        shutil.rmtree(workdir)
    log(f"reading {len(paths)} file(s)...")
    photos = prepare(paths, workdir, date, args.long_edge)
    if not photos:
        log("no usable photos after filtering")
        return 1
    if args.max_photos and len(photos) > args.max_photos:
        log(f"  using first {args.max_photos} of {len(photos)}")
        photos = photos[: args.max_photos]

    hold, total = pace(len(photos), args.target_seconds, args.min_seconds,
                       args.max_seconds, args.transition)
    out_w, out_h = ASPECTS[args.aspect]
    log(f"{len(photos)} photos, {hold:.2f}s each, {args.transition:.2f}s crossfade "
        f"-> {total:.1f}s at {out_w}x{out_h}")
    if not (args.min_seconds - 0.05 <= total <= args.max_seconds + 0.05):
        log(f"  WARNING: {total:.1f}s is outside {args.min_seconds:g}-{args.max_seconds:g}s. "
            f"Add or remove photos, or pass --max-photos.")
    elif hold > COMFY_HOLD[1]:
        need = int(-(-args.min_seconds // COMFY_HOLD[1])) + 1
        log(f"  WARNING: only {len(photos)} photo(s), so each is held {hold:.1f}s to reach "
            f"{args.min_seconds:g}s. That will drag. About {need}+ photos would pace better.")
    elif hold < COMFY_HOLD[0]:
        log(f"  NOTE: {hold:.1f}s per photo is a fast cut. Use --max-photos to slow it down.")

    graph, loops = build_graph(photos, hold, args.transition, out_w, out_h, args.fps, total)
    (workdir / "filtergraph.txt").write_text(graph.replace(";", ";\n"))

    cmd = ["ffmpeg", "-hide_banner", "-y"]
    for photo, needs_loop in zip(photos, loops):
        if needs_loop:
            # Pan clips read `t`, so they need a real stream of frames.
            cmd += ["-framerate", str(args.fps), "-loop", "1", "-t", f"{hold:.4f}"]
        # Zoom clips take the single still; zoompan generates the frames itself.
        cmd += ["-i", str(photo.work)]
    cmd += [
        "-filter_complex", graph, "-map", "[vout]", "-an",
        "-c:v", "libx264", "-profile:v", "high", "-preset", "medium", "-crf", "18",
        "-maxrate", "12M", "-bufsize", "24M", "-pix_fmt", "yuv420p",
        "-r", str(args.fps), "-movflags", "+faststart", str(args.output),
    ]

    if args.dry_run:
        print(" ".join(cmd))
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    log("rendering...")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log(result.stderr[-4000:])
        return result.returncode

    info = probe(args.output)
    stream = info["streams"][0]
    size_mb = args.output.stat().st_size / 1e6
    log(f"done: {args.output} - {float(info['format']['duration']):.1f}s, "
        f"{stream['width']}x{stream['height']}, {size_mb:.1f} MB")

    if not args.keep_workdir:
        shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
