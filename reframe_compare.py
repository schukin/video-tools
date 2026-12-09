# /// script
# requires-python = ">=3.10"
# dependencies = ["fal-client>=0.5", "python-dotenv", "httpx", "pillow"]
# ///
"""Compare AI video reframing (landscape -> portrait outpainting) on fal:
Luma Ray 3.2 Reframe vs MiniMax H3 Max Reframe vs LTX-2.3 Reframe, plus a non-AI blurred-fill baseline.

Usage:
    uv run reframe_compare.py inputs/<clip>.mov [--aspect 9:16] [--res 1080]
        [--prompt "..."] [--only luma_ray32,minimax_h3,ltx23] [--force] [--dry-run]

--dry-run prints each request and its estimated cost without calling fal.
Existing variant outputs are reused (no API cost) unless --force is given.

Writes to outputs/<clip>/reframe_<aspect>_<res>p/:
    source.mp4                 normalized upload (single video stream + audio, H.264)
    blur_fill.mp4              baseline: source letterboxed over a blurred, zoomed copy of itself
    luma_ray32.mp4, minimax_h3.mp4, ltx23.mp4
                               final: exactly the target size, trimmed to the source length,
                               source audio re-attached, model frame rate kept
    raw/<name>.mp4             untouched model output
    grid.mp4                   labeled 2x2 comparison at real speed
    still_<t>s.png             grid frames at a few timestamps
    results.json               endpoints, args, timings, estimated cost, output metadata
"""

import argparse
import json
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import fal_client
import httpx
from dotenv import load_dotenv

from interp_compare import build_grid, normalize, probe, run

# Long side in px for each --res tier; the short side follows from --aspect.
RES_LONG = {720: 1280, 1080: 1920}

# name: (endpoint, supported aspects, res tier -> model resolution value, $/second by tier, needs prompt)
MODELS = {
    "luma_ray32": ("luma/agent/ray/v3.2/reframe", {"9:16", "3:4", "1:1", "4:3", "16:9", "21:9"},
                   {720: "720p", 1080: "1080p"}, {720: 0.12, 1080: 0.36}, True),
    "minimax_h3": ("minimax/h3-max/reframe-video", {"9:16", "3:4", "1:1", "4:3", "16:9", "21:9", "9:21"},
                   {720: "768p", 1080: "1080p"}, {720: 0.08, 1080: 0.16}, False),
    "ltx23": ("fal-ai/ltx-2.3/reframe", {"9:16", "4:5", "1:1", "5:4", "16:9"},
              {720: "720p", 1080: "1080p"}, {720: 0.10, 1080: 0.20}, False),
}

DEFAULT_PROMPT = ("Seamlessly extend the scene above and below the original frame, matching its lighting, "
                  "perspective, textures and camera motion. Photorealistic, no new people or text.")


def variants(aspect: str, res: int, prompt: str | None) -> dict[str, tuple[str, dict, float]]:
    out = {}
    for name, (endpoint, aspects, res_map, price, needs_prompt) in MODELS.items():
        if aspect not in aspects:
            continue
        args = {"aspect_ratio": aspect, "resolution": res_map[res]}
        aw, ah = map(int, aspect.split(":"))
        if name == "luma_ray32" and ah > aw and res == 1080:
            # Luma: "1080p resolution is not yet available for vertical reframe"; finalize() upscales.
            args["resolution"] = "720p"
            price = {1080: price[720]}
        if needs_prompt or prompt:
            args["prompt"] = prompt or DEFAULT_PROMPT
        out[name] = (endpoint, args, price[res])
    return out


def target_size(aspect: str, res: int) -> tuple[int, int]:
    aw, ah = map(int, aspect.split(":"))
    long = RES_LONG[res]
    if ah >= aw:
        h = long
        w = round(long * aw / ah / 2) * 2
    else:
        w = long
        h = round(long * ah / aw / 2) * 2
    return w, h


def download(url: str, out: Path) -> None:
    with httpx.stream("GET", url, timeout=600, follow_redirects=True) as r:
        r.raise_for_status()
        with open(out, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)


def blur_fill(src: Path, w: int, h: int, out: Path) -> None:
    """Non-AI baseline: source fit inside w x h, over a blurred copy scaled to cover."""
    run(["ffmpeg", "-y", "-i", str(src), "-map", "0:a:0?",
         "-filter_complex",
         f"[0:v]split[a][b];"
         f"[a]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},boxblur=40:2[bg];"
         f"[b]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
         f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]",
         "-map", "[v]", "-c:v", "libx264", "-crf", "14", "-preset", "slow", "-pix_fmt", "yuv420p",
         "-c:a", "copy", "-movflags", "+faststart", str(out)])


def finalize(raw: Path, source: Path, w: int, h: int, duration: float, out: Path) -> None:
    """Cover-scale to exactly w x h (center crop any overshoot), trim to the source length
    (some models pad to 5s), and take audio from the source."""
    run(["ffmpeg", "-y", "-i", str(raw), "-i", str(source),
         "-map", "0:v:0", "-map", "1:a:0?",
         "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={w}:{h},setsar=1",
         "-t", f"{duration:.3f}",
         "-c:v", "libx264", "-crf", "14", "-preset", "slow", "-pix_fmt", "yuv420p",
         "-c:a", "copy", "-movflags", "+faststart", str(out)])


def reframe(name: str, endpoint: str, args: dict, video_url: str, raw: Path) -> dict:
    t0 = time.time()
    print(f"[{name}] submitting to {endpoint} {args}", flush=True)
    result = fal_client.subscribe(endpoint, arguments={"video_url": video_url, **args})
    elapsed = time.time() - t0
    download(result["video"]["url"], raw)
    meta = probe(raw)
    print(f"[{name}] done in {elapsed:.1f}s -> {raw} "
          f"({meta['width']}x{meta['height']} @ {meta['r_frame_rate']}, {meta['nb_read_frames']} frames)",
          flush=True)
    extra = {k: v for k, v in result.items() if k != "video"}
    return {"endpoint": endpoint, "args": args, "seconds": round(elapsed, 1),
            "url": result["video"]["url"], "raw_probe": meta, "response": extra}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("clip", type=Path)
    ap.add_argument("--aspect", default="9:16", help="target aspect ratio (default 9:16)")
    ap.add_argument("--res", type=int, choices=sorted(RES_LONG), default=1080, help="output tier (default 1080)")
    ap.add_argument("--prompt", help="describe what should fill the new area (Luma requires one; a generic default is used)")
    ap.add_argument("--only", help="comma list of: " + ",".join(MODELS))
    ap.add_argument("--force", action="store_true", help="re-run variants whose output already exists")
    ap.add_argument("--dry-run", action="store_true", help="print requests and estimated cost, call nothing")
    a = ap.parse_args()

    w, h = target_size(a.aspect, a.res)
    outdir = Path("outputs") / a.clip.stem / f"reframe_{a.aspect.replace(':', 'x')}_{a.res}p"
    (outdir / "raw").mkdir(parents=True, exist_ok=True)

    source = outdir / "source.mp4"
    if not source.exists() or a.force:
        print(f"normalizing {a.clip} -> {source}", flush=True)
        normalize(a.clip, source)
    src = probe(source)
    duration = float(src["duration"])
    print(f"source {src['width']}x{src['height']} @ {src['r_frame_rate']}, {duration:.2f}s -> {w}x{h} ({a.aspect})",
          flush=True)

    all_variants = variants(a.aspect, a.res, a.prompt)
    for name in MODELS:
        if name not in all_variants:
            print(f"[{name}] skipped: does not support aspect {a.aspect}")
    todo = dict(all_variants)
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

    # Luma bills per started source second; the others per second. Estimates only.
    def billed(name: str) -> float:
        return math.ceil(duration) if name == "luma_ray32" else round(duration, 2)

    total = 0.0
    for name, (ep, args, price) in todo.items():
        est = billed(name) * price
        total += est
        print(f"[{name}] {ep} {args}  ~${est:.2f} ({billed(name)}s x ${price}/s)")
    print(f"estimated cost for {len(todo)} call(s): ~${total:.2f}")
    if a.dry_run:
        return

    load_dotenv()
    key = os.environ.get("FAL_KEY") or os.environ.get("FAL_API_KEY")
    if not key:
        sys.exit("Set FAL_KEY or FAL_API_KEY in .env")
    os.environ["FAL_KEY"] = key

    blur_fill(source, w, h, outdir / "blur_fill.mp4")

    if todo:
        print("uploading source to fal storage", flush=True)
        video_url = fal_client.upload_file(str(source))
        with ThreadPoolExecutor(max_workers=len(todo)) as pool:
            futures = {name: pool.submit(reframe, name, ep, args, video_url, outdir / "raw" / f"{name}.mp4")
                       for name, (ep, args, _) in todo.items()}
            for name, fut in futures.items():
                try:
                    results[name] = fut.result()
                    results[name]["est_cost_usd"] = round(billed(name) * todo[name][2], 2)
                except Exception as e:  # keep the others even if one variant fails
                    print(f"[{name}] FAILED: {e}", flush=True)
                    results[name] = {"error": str(e)}

    for name in all_variants:
        # Variants left out by --only still appear in the grid if they ran before.
        if name not in results and "raw_probe" in prev.get(name, {}) and (outdir / "raw" / f"{name}.mp4").exists():
            results[name] = prev[name]
        if "raw_probe" in results.get(name, {}):
            finalize(outdir / "raw" / f"{name}.mp4", source, w, h, duration, outdir / f"{name}.mp4")
            results[name]["file"] = f"{name}.mp4"

    prev_path.write_text(json.dumps(
        {"source": str(a.clip), "source_probe": src, "aspect": a.aspect, "size": [w, h],
         "variants": {**prev, **results}}, indent=2))

    tiles = [("blur fill (no AI)", outdir / "blur_fill.mp4")] + [
        (name.replace("_", " "), outdir / results[name]["file"])
        for name in all_variants if "file" in results.get(name, {})
    ]
    if len(tiles) > 1:
        print("building comparison grid and stills", flush=True)
        grid = outdir / "grid.mp4"
        build_grid(tiles, 30, grid, tile_w=w // 2 if len(tiles) == 4 else min(w, 1920 // len(tiles)) // 2 * 2)
        for t in (0.5, duration / 2, max(0.0, duration - 0.5)):
            png = outdir / f"still_{t:.1f}s.png"
            run(["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", str(grid), "-frames:v", "1", "-update", "1", str(png)])
            print(f"  {png}")
    print(f"\nall outputs in {outdir}/")


if __name__ == "__main__":
    main()
