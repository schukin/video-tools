# /// script
# requires-python = ">=3.10"
# dependencies = ["fal-client>=0.5", "python-dotenv", "httpx", "pillow"]
# ///
"""Compare video upscalers on fal (Topaz Proteus vs SeedVR2) against a plain Lanczos resize.

Usage:
    uv run upscale_compare.py outputs/IMG_3027/apollo_story_crop.mp4 [--size 1080x1920]
        [--only topaz_proteus,seedvr2] [--force]

Each model is asked for the scale factor that reaches the target height, then the result is
resized to exactly --size (Lanczos) with the source audio re-attached.

Writes to <input dir>/upscale_<input stem>_<W>x<H>/:
    lanczos.mp4, topaz_proteus.mp4, seedvr2.mp4   final, exactly --size
    raw/<name>.mp4                                 untouched model output
    grid.mp4                                       side-by-side at real speed
    zoom_<t>.png                                   2x crops of the subjects at a few timestamps
    results.json
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import fal_client
import httpx
from dotenv import load_dotenv

from interp_compare import build_grid, label_png, probe, run


def variants(factor: float) -> dict[str, tuple[str, dict]]:
    return {
        "topaz_proteus": (
            "fal-ai/topaz/upscale/video",
            {"model": "Proteus", "upscale_factor": round(factor, 4), "H264_output": True},
        ),
        "seedvr2": (
            "fal-ai/seedvr/upscale/video",
            # fal caps SeedVR2 at 2.9x; finalize() resizes the last bit to the exact target.
            {"upscale_mode": "factor", "upscale_factor": min(round(factor, 4), 2.9), "output_quality": "maximum"},
        ),
    }


def download(url: str, out: Path) -> None:
    with httpx.stream("GET", url, timeout=600, follow_redirects=True) as r:
        r.raise_for_status()
        with open(out, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)


def finalize(src_video: Path, audio_from: Path, w: int, h: int, fps: int, out: Path) -> None:
    """Resize to cover w x h (center-cropping any overshoot, e.g. SeedVR2 pads width to 1088), re-stamp frames at exactly `fps` (models report e.g. 59 or
    59.3 fps with the right frame count), and take audio from the original crop."""
    run(["ffmpeg", "-y", "-i", str(src_video), "-i", str(audio_from),
         "-map", "0:v:0", "-map", "1:a:0?",
         "-vf", f"setpts=N/{fps}/TB,scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={w}:{h},setsar=1", "-r", str(fps),
         "-c:v", "libx264", "-crf", "14", "-preset", "slow", "-pix_fmt", "yuv420p",
         "-c:a", "copy", "-movflags", "+faststart", "-shortest", str(out)])


def upscale(name: str, endpoint: str, args: dict, video_url: str, raw: Path) -> dict:
    t0 = time.time()
    print(f"[{name}] submitting to {endpoint} {args}", flush=True)
    result = fal_client.subscribe(endpoint, arguments={"video_url": video_url, **args})
    elapsed = time.time() - t0
    download(result["video"]["url"], raw)
    meta = probe(raw)
    print(f"[{name}] done in {elapsed:.1f}s -> {raw} "
          f"({meta['width']}x{meta['height']} @ {meta['r_frame_rate']}, {meta['nb_read_frames']} frames)",
          flush=True)
    return {"endpoint": endpoint, "args": args, "seconds": round(elapsed, 1),
            "url": result["video"]["url"], "raw_probe": meta}


def zoom_stills(tiles: list[tuple[str, Path]], outdir: Path, w: int, h: int) -> list[Path]:
    """Crop the middle band (where the subjects are) at a few timestamps, 2x nearest-neighbour."""
    cw, ch = w // 2, h // 4
    cx, cy = (w - cw) // 2, int(h * 0.22)  # faces / upper bodies
    pngs = []
    for t in (0.5, 1.5, 2.5):
        out = outdir / f"zoom_{t:.1f}s.png"
        inputs, filters = [], []
        n = len(tiles)
        for i, (label, path) in enumerate(tiles):
            png = outdir / f".zlabel_{i}.png"
            label_png(label, png, size=max(36, w // 20))
            inputs += ["-ss", str(t), "-i", str(path)]
            filters.append(f"[{i}:v:0]crop={cw}:{ch}:{cx}:{cy},scale=iw*2:ih*2:flags=neighbor[c{i}];"
                           f"[c{i}][{n + i}:v]overlay=12:12[v{i}]")
        for i in range(n):
            inputs += ["-i", str(outdir / f".zlabel_{i}.png")]
        filters.append("".join(f"[v{i}]" for i in range(n)) + f"hstack=inputs={n}[out]")
        run(["ffmpeg", "-y", *inputs, "-filter_complex", ";".join(filters),
             "-map", "[out]", "-frames:v", "1", "-update", "1", str(out)])
        for i in range(n):
            (outdir / f".zlabel_{i}.png").unlink()
        pngs.append(out)
    return pngs


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("clip", type=Path)
    ap.add_argument("--size", default="1080x1920", help="final WxH (default: Instagram Story)")
    ap.add_argument("--only", help="comma list of: topaz_proteus,seedvr2")
    ap.add_argument("--force", action="store_true", help="re-run variants whose output already exists")
    a = ap.parse_args()

    load_dotenv()
    key = os.environ.get("FAL_KEY") or os.environ.get("FAL_API_KEY")
    if not key:
        sys.exit("Set FAL_KEY or FAL_API_KEY in .env")
    os.environ["FAL_KEY"] = key

    w, h = map(int, a.size.lower().split("x"))
    src = probe(a.clip)
    sw, sh = int(src["width"]), int(src["height"])
    fps = round(eval(src["r_frame_rate"]))  # "60/1"
    factor = max(w / sw, h / sh)
    print(f"source {sw}x{sh} @ {fps}fps -> {w}x{h} (factor {factor:.4f})", flush=True)

    outdir = a.clip.parent / f"upscale_{a.clip.stem}_{w}x{h}"
    (outdir / "raw").mkdir(parents=True, exist_ok=True)

    finalize(a.clip, a.clip, w, h, fps, outdir / "lanczos.mp4")

    todo = variants(factor)
    if a.only:
        todo = {k: v for k, v in todo.items() if k in a.only.split(",")}

    prev_path = outdir / "results.json"
    prev = json.loads(prev_path.read_text())["variants"] if prev_path.exists() else {}
    results: dict[str, dict] = {}
    for name in list(todo):
        if not a.force and (outdir / "raw" / f"{name}.mp4").exists() and "raw_probe" in prev.get(name, {}):
            print(f"[{name}] reusing existing raw output (use --force to re-run)")
            results[name] = prev[name]
            del todo[name]

    if todo:
        print("uploading source to fal storage", flush=True)
        video_url = fal_client.upload_file(str(a.clip))
        with ThreadPoolExecutor(max_workers=len(todo)) as pool:
            futures = {name: pool.submit(upscale, name, ep, args, video_url, outdir / "raw" / f"{name}.mp4")
                       for name, (ep, args) in todo.items()}
            for name, fut in futures.items():
                try:
                    results[name] = fut.result()
                except Exception as e:  # keep the others even if one variant fails
                    print(f"[{name}] FAILED: {e}", flush=True)
                    results[name] = {"error": str(e)}

    for name in variants(factor):
        if "raw_probe" in results.get(name, {}):
            finalize(outdir / "raw" / f"{name}.mp4", a.clip, w, h, fps, outdir / f"{name}.mp4")
            results[name]["file"] = f"{name}.mp4"

    prev_path.write_text(json.dumps(
        {"source": str(a.clip), "size": [w, h], "factor": factor, "variants": results}, indent=2))

    tiles = [("lanczos (no AI)", outdir / "lanczos.mp4")] + [
        (name.replace("_", " "), outdir / results[name]["file"])
        for name in variants(factor) if "file" in results.get(name, {})
    ]
    print("building comparison grid and zoomed stills", flush=True)
    build_grid(tiles, fps, outdir / "grid.mp4", tile_w=720)
    for p in zoom_stills(tiles, outdir, w, h):
        print(f"  {p}")
    print(f"\nall outputs in {outdir}/")


if __name__ == "__main__":
    main()
