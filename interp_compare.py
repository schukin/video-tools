# /// script
# requires-python = ">=3.10"
# dependencies = ["fal-client>=0.5", "python-dotenv", "httpx", "pillow"]
# ///
"""Compare 30->60 fps frame interpolation on fal: RIFE vs Topaz (Apollo, Chronos).

Usage:
    uv run interp_compare.py inputs/IMG_3027.mov [--fps 60] [--only rife,topaz_apollo] [--force]

Existing variant outputs are reused (no API cost) unless --force is given.

Writes to outputs/<clip>/:
    source.mp4            normalized upload (single video stream, H.264)
    rife.mp4, topaz_apollo.mp4, topaz_chronos.mp4
    grid.mp4              2x2 labeled comparison at real speed
    grid_slow.mp4         same grid at 1/4 speed (artifacts are easier to spot)
    results.json          endpoints, args, timings, output metadata
"""

import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import fal_client
import httpx
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont


def variants(fps: int) -> dict[str, tuple[str, dict]]:
    return {
        "rife": (
            "fal-ai/rife/video",
            # 1 generated frame between each pair doubles 30 -> 60. Pin fps explicitly:
            # the "calculated" fps comes out as 59.
            {"num_frames": max(1, round(fps / 30) - 1), "use_calculated_fps": False, "fps": fps},
        ),
        "topaz_apollo": (
            "topaz/interpolate/video",
            {"model": "Apollo", "target_fps": fps, "H264_output": True},
        ),
        "topaz_chronos": (
            "topaz/interpolate/video",
            {"model": "Chronos", "target_fps": fps, "H264_output": True},
        ),
    }


def run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
         "-show_entries", "stream=codec_name,width,height,r_frame_rate,nb_read_frames,duration",
         "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)["streams"][0]


def normalize(src: Path, dst: Path) -> None:
    # iPhone Live Photo MOVs carry several extra video/metadata streams; send only the main one.
    run(["ffmpeg", "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
         "-c:v", "libx264", "-crf", "12", "-preset", "slow", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)])


def interpolate(name: str, endpoint: str, args: dict, video_url: str, out: Path) -> dict:
    t0 = time.time()
    print(f"[{name}] submitting to {endpoint} {args}", flush=True)
    result = fal_client.subscribe(endpoint, arguments={"video_url": video_url, **args})
    elapsed = time.time() - t0
    url = result["video"]["url"]
    with httpx.stream("GET", url, timeout=300, follow_redirects=True) as r:
        r.raise_for_status()
        with open(out, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    meta = probe(out)
    print(f"[{name}] done in {elapsed:.1f}s -> {out} "
          f"({meta['width']}x{meta['height']} @ {meta['r_frame_rate']}, {meta['nb_read_frames']} frames)",
          flush=True)
    return {"endpoint": endpoint, "args": args, "seconds": round(elapsed, 1),
            "url": url, "file": out.name, "probe": meta}


def label_png(text: str, path: Path, size: int = 36) -> None:
    font = None
    for f in ("/System/Library/Fonts/Helvetica.ttc", "/System/Library/Fonts/SFNS.ttf"):
        try:
            font = ImageFont.truetype(f, size)
            break
        except OSError:
            pass
    font = font or ImageFont.load_default()
    x0, y0, x1, y1 = ImageDraw.Draw(Image.new("RGBA", (1, 1))).textbbox((0, 0), text, font=font)
    pad = size // 3
    img = Image.new("RGBA", (x1 - x0 + 2 * pad, y1 - y0 + 2 * pad), (0, 0, 0, 150))
    ImageDraw.Draw(img).text((pad - x0, pad - y0), text, font=font, fill="white")
    img.save(path)


def build_grid(tiles: list[tuple[str, Path]], fps: int, out: Path, slow: float = 1.0, tile_w: int = 960) -> None:
    """2x2 grid (or 1xN) with labels, everything resampled to `fps` and `tile_w` px wide."""
    n = len(tiles)
    inputs, filters = [], []
    for i, (label, path) in enumerate(tiles):
        png = out.parent / f".label_{i}.png"
        label_png(label, png)
        inputs += ["-i", str(path)]
        filters.append(
            f"[{i}:v:0]fps={fps},scale={tile_w}:-2,setpts={slow}*(PTS-STARTPTS)[b{i}];"
            f"[b{i}][{n + i}:v]overlay=16:16[v{i}]"
        )
    for i in range(n):
        inputs += ["-i", str(out.parent / f".label_{i}.png")]
    if n == 4:
        filters.append("[v0][v1]hstack[top];[v2][v3]hstack[bot];[top][bot]vstack,format=yuv420p[out]")
    else:
        filters.append("".join(f"[v{i}]" for i in range(n)) + f"hstack=inputs={n},format=yuv420p[out]")
    run(["ffmpeg", "-y", *inputs, "-filter_complex", ";".join(filters), "-map", "[out]",
         "-r", str(fps), "-c:v", "libx264", "-crf", "16", str(out)])
    for i in range(n):
        (out.parent / f".label_{i}.png").unlink()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("clip", type=Path)
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--only", help="comma list of: rife,topaz_apollo,topaz_chronos")
    ap.add_argument("--force", action="store_true", help="re-run variants whose output already exists")
    a = ap.parse_args()

    load_dotenv()
    key = os.environ.get("FAL_KEY") or os.environ.get("FAL_API_KEY")
    if not key:
        sys.exit("Set FAL_KEY or FAL_API_KEY in .env")
    os.environ["FAL_KEY"] = key

    outdir = Path("outputs") / a.clip.stem
    outdir.mkdir(parents=True, exist_ok=True)

    source = outdir / "source.mp4"
    print(f"normalizing {a.clip} -> {source}", flush=True)
    normalize(a.clip, source)
    print("uploading source to fal storage", flush=True)
    video_url = fal_client.upload_file(str(source))

    todo = variants(a.fps)
    if a.only:
        todo = {k: v for k, v in todo.items() if k in a.only.split(",")}

    results: dict[str, dict] = {}
    prev_path = outdir / "results.json"
    prev = json.loads(prev_path.read_text())["variants"] if prev_path.exists() else {}
    for name in list(todo):
        if not a.force and (outdir / f"{name}.mp4").exists() and "file" in prev.get(name, {}):
            print(f"[{name}] reusing existing {outdir / (name + '.mp4')} (use --force to re-run)")
            results[name] = prev[name]
            del todo[name]

    with ThreadPoolExecutor(max_workers=max(1, len(todo))) as pool:
        futures = {name: pool.submit(interpolate, name, ep, args, video_url, outdir / f"{name}.mp4")
                   for name, (ep, args) in todo.items()}
        for name, fut in futures.items():
            try:
                results[name] = fut.result()
            except Exception as e:  # keep the others even if one variant fails
                print(f"[{name}] FAILED: {e}", flush=True)
                results[name] = {"error": str(e)}

    (outdir / "results.json").write_text(json.dumps(
        {"source": str(a.clip), "source_probe": probe(source), "variants": results}, indent=2))

    tiles = [("source 30fps", source)] + [
        (name.replace("_", " "), outdir / results[name]["file"])
        for name in variants(a.fps) if "file" in results.get(name, {})
    ]
    if len(tiles) > 1:
        print("building comparison grids", flush=True)
        build_grid(tiles, a.fps, outdir / "grid.mp4")
        build_grid(tiles, a.fps, outdir / "grid_slow.mp4", slow=4.0)
    print(f"\nall outputs in {outdir}/")


if __name__ == "__main__":
    main()
