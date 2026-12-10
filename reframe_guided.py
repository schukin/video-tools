# /// script
# requires-python = ">=3.10"
# dependencies = ["fal-client>=0.5", "python-dotenv", "httpx", "pillow", "numpy"]
# ///
"""Reframe a video to a taller aspect using a guide photo (e.g. one that shows what the cropped-off
part of the subjects looks like), and compare against Luma Ray 3.2 without the photo.

Pipeline:
  1. Place the source on the target canvas (--place: 0 = top, 1 = bottom, 0.5 = centered).
  2. first frame (--frame-model): FLUX Kontext inpaint (mask + guide photo as reference, default),
     Bria Expand (pixel-exact, prompt only) or Nano Banana Pro (padded frame + guide; tends to re-pose
     the scene, so it may not line up with the video). The original pixels are pasted back afterwards.
  3. wan_vace: Wan VACE 14B outpaints the padded video under a mask, with that first frame and the
     guide photo as references (720p max).
  4. luma_ray32: Luma Ray 3.2 Reframe with the same placement and prompt, no image guidance.
  Each result is upscaled to --size, gets the original pixels pasted back over the source area
  (feathered edges), and the source audio.

Usage:
    uv run reframe_guided.py inputs/<clip>.mov --guide inputs/<photo>.png --prompt-file outputs/<prompt>.txt
        [--aspect 9:16] [--size 1080x1920] [--place 0.4] [--only first_frame,wan_vace,luma_ray32]
        [--force] [--dry-run]

Keep prompt files in outputs/ (they describe private media). Existing outputs are reused unless --force.

Writes to outputs/<clip>/guided_<aspect>/:
    source.mp4, padded.mp4, mask.mp4     inputs sent to the models (padded/mask at 720p)
    first_frame_<model>_raw.png, first_frame_<model>.png  model output, and with the original pasted back
    raw/<name>.mp4                        untouched model output
    wan_vace.mp4, luma_ray32.mp4          final
    grid.mp4, still_<t>s.png, results.json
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
import numpy as np
from dotenv import load_dotenv
from PIL import Image, ImageFilter

from interp_compare import build_grid, normalize, probe, run

WORK_W, WORK_H = 720, 1280  # Wan VACE tops out at 720p
FEATHER = 24  # px (at final size) of blend where pasted-back original meets generated content

IMAGE_INSTRUCTIONS = (
    "Image 1 is a tall frame in which only a band is real photo content; the flat grey areas are empty. "
    "Fill every grey area so the result is one seamless, photorealistic photo. Do not change, move, or rescale "
    "the real content in image 1. Image 2 is another photo of the same people at the same moment: use it as the "
    "reference for everything that is hidden in image 1, especially their lower legs, trousers and shoes, "
    "so they are shown head to toe. Scene: "
)


KONTEXT_INSTRUCTIONS = (
    "Fill the masked areas so the photo becomes one seamless tall frame. Continue the people's bodies "
    "downward to show them head to toe, with legs, trousers and shoes matching the reference image. Scene: "
)


def download(url: str, out: Path) -> None:
    with httpx.stream("GET", url, timeout=600, follow_redirects=True) as r:
        r.raise_for_status()
        with open(out, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)


def placement(sw: int, sh: int, w: int, h: int, place: float) -> tuple[int, int, int, int]:
    """Scale the source to fit the canvas width (or height for wider canvases) and position it.
    Returns x, y, width, height of the source rectangle on a w x h canvas."""
    s = min(w / sw, h / sh)
    pw, ph = round(sw * s / 2) * 2, round(sh * s / 2) * 2
    if pw == w:  # taller canvas: slide vertically
        return 0, round((h - ph) * place / 2) * 2, pw, ph
    return round((w - pw) * place / 2) * 2, 0, pw, ph


def make_padded_and_mask(source: Path, rect: tuple[int, int, int, int], w: int, h: int,
                         padded: Path, mask: Path) -> None:
    x, y, pw, ph = rect
    run(["ffmpeg", "-y", "-i", str(source), "-map", "0:v:0",
         "-vf", f"scale={pw}:{ph}:flags=lanczos,pad={w}:{h}:{x}:{y}:color=0x808080,setsar=1",
         "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p", str(padded)])
    # white = generate, black = keep
    run(["ffmpeg", "-y", "-i", str(source), "-map", "0:v:0",
         "-vf", f"scale={pw}:{ph},geq=lum=0:cb=128:cr=128,pad={w}:{h}:{x}:{y}:color=white,setsar=1",
         "-c:v", "libx264", "-crf", "0", "-pix_fmt", "yuv420p", str(mask)])


def feather_alpha(pw: int, ph: int, rect: tuple[int, int, int, int], w: int, h: int, out: Path) -> None:
    """Alpha for pasting the original back: opaque inside, ramps to 0 over FEATHER px on edges that
    border generated content (edges touching the canvas border stay hard)."""
    x, y, _, _ = rect
    a = np.ones((ph, pw), np.float32)
    ramp = np.linspace(0, 1, FEATHER, dtype=np.float32)
    if y > 0:
        a[:FEATHER] *= ramp[:, None]
    if y + ph < h:
        a[-FEATHER:] *= ramp[::-1, None]
    if x > 0:
        a[:, :FEATHER] *= ramp[None, :]
    if x + pw < w:
        a[:, -FEATHER:] *= ramp[None, ::-1]
    Image.fromarray((a * 255).astype(np.uint8), "L").save(out)


def paste_back_image(gen: Image.Image, orig: Image.Image, rect, alpha: Path) -> Image.Image:
    x, y, pw, ph = rect
    out = gen.copy()
    out.paste(orig.resize((pw, ph), Image.LANCZOS), (x, y), Image.open(alpha))
    return out


def band_diff(gen: Image.Image, orig: Image.Image, rect) -> float:
    """Mean abs difference (0-255) in the source band; large values mean the model moved the content."""
    x, y, pw, ph = rect
    g = np.asarray(gen.crop((x, y, x + pw, y + ph)).convert("L").resize((256, 256)), np.float32)
    o = np.asarray(orig.convert("L").resize((256, 256)), np.float32)
    return float(np.abs(g - o).mean())


def finalize(raw: Path, source: Path, alpha: Path, rect, w: int, h: int, duration: float, fps: str,
             out: Path) -> None:
    """Scale model output to w x h at the source frame rate, paste the original back (feathered), add audio."""
    x, y, pw, ph = rect
    run(["ffmpeg", "-y", "-i", str(raw), "-i", str(source), "-loop", "1", "-i", str(alpha),
         "-filter_complex",
         f"[0:v]fps={fps},scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={w}:{h},setsar=1[bg];"
         f"[1:v]scale={pw}:{ph}:flags=lanczos,format=yuva420p[src];[2:v]format=gray,scale={pw}:{ph}[a];"
         f"[src][a]alphamerge[fg];[bg][fg]overlay={x}:{y}:shortest=1,format=yuv420p[v]",
         "-map", "[v]", "-map", "1:a:0?", "-t", f"{duration:.3f}",
         "-c:v", "libx264", "-crf", "14", "-preset", "slow", "-c:a", "aac", "-b:a", "192k",
         "-movflags", "+faststart", str(out)])


def call(name: str, endpoint: str, args: dict) -> tuple[dict, float]:
    t0 = time.time()
    shown = {k: (v[:80] + "…" if isinstance(v, str) and len(v) > 80 else v) for k, v in args.items()}
    print(f"[{name}] submitting to {endpoint} {shown}", flush=True)
    result = fal_client.subscribe(endpoint, arguments=args)
    return result, time.time() - t0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("clip", type=Path)
    ap.add_argument("--guide", type=Path, required=True, help="photo showing what the cropped-off parts look like")
    ap.add_argument("--prompt-file", type=Path, required=True, help="scene description (keep it in outputs/)")
    ap.add_argument("--aspect", default="9:16")
    ap.add_argument("--size", default="1080x1920", help="final WxH")
    ap.add_argument("--place", type=float, default=0.5, help="0 = source at top, 1 = at bottom (default 0.5)")
    ap.add_argument("--frame-model", choices=["kontext_inpaint", "bria_expand", "nano_banana"],
                    default="kontext_inpaint", help="model for the guided first frame (default kontext_inpaint)")
    ap.add_argument("--only", help="comma list of: first_frame,wan_vace,luma_ray32")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    w, h = map(int, a.size.lower().split("x"))
    prompt = a.prompt_file.read_text().strip()
    outdir = Path("outputs") / a.clip.stem / f"guided_{a.aspect.replace(':', 'x')}"
    (outdir / "raw").mkdir(parents=True, exist_ok=True)
    only = set(a.only.split(",")) if a.only else {"first_frame", "wan_vace", "luma_ray32"}

    source = outdir / "source.mp4"
    if not source.exists() or a.force:
        normalize(a.clip, source)
    src = probe(source)
    sw, sh, duration, fps = int(src["width"]), int(src["height"]), float(src["duration"]), src["r_frame_rate"]
    rect = placement(sw, sh, w, h, a.place)
    work_rect = placement(sw, sh, WORK_W, WORK_H, a.place)
    print(f"source {sw}x{sh} @ {fps}, {duration:.2f}s -> {w}x{h}, source at {rect}", flush=True)

    padded, mask = outdir / "padded.mp4", outdir / "mask.mp4"
    make_padded_and_mask(source, work_rect, WORK_W, WORK_H, padded, mask)
    alpha = outdir / ".alpha.png"
    feather_alpha(rect[2], rect[3], rect, w, h, alpha)
    f0 = outdir / "source_f0.png"
    run(["ffmpeg", "-y", "-i", str(source), "-frames:v", "1", "-update", "1", str(f0)])
    padded_f0 = outdir / "padded_f0.png"
    canvas = Image.new("RGB", (w, h), (128, 128, 128))
    canvas.paste(Image.open(f0).convert("RGB").resize(rect[2:], Image.LANCZOS), rect[:2])
    canvas.save(padded_f0)
    mask_f0 = outdir / "mask_f0.png"  # white = generate
    m = Image.new("L", (w, h), 255)
    m.paste(0, (rect[0], rect[1], rect[0] + rect[2], rect[1] + rect[3]))
    m.save(mask_f0)

    y_norm, h_norm = rect[1] / h, rect[3] / h
    x_norm, w_norm = rect[0] / w, rect[2] / w
    # $ estimates: Nano Banana $0.15/image; VACE $0.08 per 16fps-second at 720p; Luma $0.12 per started s at 720p
    est = {"first_frame": {"nano_banana": 0.15, "kontext_inpaint": 0.07, "bria_expand": 0.04}[a.frame_model], "wan_vace": round(0.08 * duration, 2), "luma_ray32": round(0.12 * math.ceil(duration), 2)}
    prev_path = outdir / "results.json"
    results = json.loads(prev_path.read_text())["steps"] if prev_path.exists() else {}
    first_frame = outdir / f"first_frame_{a.frame_model}.png"
    done = {"first_frame": first_frame.exists(), "wan_vace": (outdir / "raw/wan_vace.mp4").exists(),
            "luma_ray32": (outdir / "raw/luma_ray32.mp4").exists()}
    todo = [s for s in ("first_frame", "wan_vace", "luma_ray32") if s in only and (a.force or not done[s])]
    if "wan_vace" in todo and "first_frame" not in todo and not done["first_frame"]:
        todo.insert(0, "first_frame")
    for s in todo:
        print(f"[{s}] ~${est[s]:.2f}")
    print(f"estimated cost: ~${sum(est[s] for s in todo):.2f}")
    if a.dry_run:
        return

    load_dotenv()
    key = os.environ.get("FAL_KEY") or os.environ.get("FAL_API_KEY")
    if not key:
        sys.exit("Set FAL_KEY or FAL_API_KEY in .env")
    os.environ["FAL_KEY"] = key

    up = {}
    if todo:
        print("uploading inputs to fal storage", flush=True)
        up = {k: fal_client.upload_file(str(p)) for k, p in
              {"guide": a.guide, "source": source, "padded": padded, "mask": mask, "padded_f0": padded_f0,
               "mask_f0": mask_f0, "source_f0": f0}.items()}

    def luma() -> dict:
        args = {"video_url": up["source"], "prompt": prompt, "aspect_ratio": a.aspect, "resolution": "720p",
                "source_position": {"x_norm": x_norm, "y_norm": y_norm, "w_norm": w_norm, "h_norm": h_norm}}
        r, t = call("luma_ray32", "luma/agent/ray/v3.2/reframe", args)
        download(r["video"]["url"], outdir / "raw/luma_ray32.mp4")
        return {"endpoint": "luma/agent/ray/v3.2/reframe", "seconds": round(t, 1), "est_cost_usd": est["luma_ray32"],
                "raw_probe": probe(outdir / "raw/luma_ray32.mp4")}

    with ThreadPoolExecutor(max_workers=2) as pool:
        luma_fut = pool.submit(luma) if "luma_ray32" in todo else None

        if "first_frame" in todo:
            fm = a.frame_model
            endpoint, args = {
                "nano_banana": ("fal-ai/nano-banana-pro/edit",
                                {"prompt": IMAGE_INSTRUCTIONS + prompt, "image_urls": [up["padded_f0"], up["guide"]],
                                 "aspect_ratio": a.aspect, "resolution": "2K", "output_format": "png"}),
                "kontext_inpaint": ("fal-ai/flux-kontext-lora/inpaint",
                                    {"prompt": KONTEXT_INSTRUCTIONS + prompt, "image_url": up["padded_f0"],
                                     "mask_url": up["mask_f0"], "reference_image_url": up["guide"],
                                     "strength": 1.0, "output_format": "png"}),
                "bria_expand": ("bria/fibo-edit-1.5/expand",
                                {"prompt": prompt, "image_url": up["source_f0"], "canvas_size": [w, h],
                                 "original_image_size": list(rect[2:]), "original_image_location": list(rect[:2])}),
            }[fm]
            r, t = call(f"first_frame:{fm}", endpoint, args)
            raw_png = outdir / f"first_frame_{fm}_raw.png"
            download((r.get("images") or [r.get("image")])[0]["url"], raw_png)
            gen = Image.open(raw_png).convert("RGB")
            gen_size = gen.size
            gen = gen.resize((w, h), Image.LANCZOS)
            orig = Image.open(f0).convert("RGB")
            diff = band_diff(gen, orig, rect)
            paste_back_image(gen, orig, rect, alpha).save(first_frame)
            print(f"[first_frame:{fm}] done in {t:.1f}s ({gen_size[0]}x{gen_size[1]}), band diff {diff:.1f} "
                  f"(>~20 means the model shifted the original content)", flush=True)
            results[f"first_frame_{fm}"] = {"endpoint": endpoint, "seconds": round(t, 1),
                                            "est_cost_usd": est["first_frame"], "raw_size": gen_size, "band_diff": diff}

        if "wan_vace" in todo:
            ff_work = outdir / ".first_frame_work.png"
            Image.open(first_frame).resize((WORK_W, WORK_H), Image.LANCZOS).save(ff_work)
            args = {"prompt": prompt, "task": "outpainting", "video_url": up["padded"], "mask_video_url": up["mask"],
                    "first_frame_url": fal_client.upload_file(str(ff_work)), "ref_image_urls": [up["guide"]],
                    "resolution": "720p", "aspect_ratio": a.aspect,
                    "match_input_num_frames": True, "match_input_frames_per_second": True}
            try:
                r, t = call("wan_vace", "fal-ai/wan-vace-14b", args)
                download(r["video"]["url"], outdir / "raw/wan_vace.mp4")
                results["wan_vace"] = {"endpoint": "fal-ai/wan-vace-14b", "seconds": round(t, 1),
                                       "est_cost_usd": est["wan_vace"], "raw_probe": probe(outdir / "raw/wan_vace.mp4")}
                print(f"[wan_vace] done in {t:.1f}s", flush=True)
            except Exception as e:
                print(f"[wan_vace] FAILED: {e}", flush=True)
                results["wan_vace"] = {"error": str(e)}

        if luma_fut:
            try:
                results["luma_ray32"] = luma_fut.result()
                print(f"[luma_ray32] done in {results['luma_ray32']['seconds']}s", flush=True)
            except Exception as e:
                print(f"[luma_ray32] FAILED: {e}", flush=True)
                results["luma_ray32"] = {"error": str(e)}

    tiles = []
    for name in ("wan_vace", "luma_ray32"):
        raw = outdir / "raw" / f"{name}.mp4"
        if raw.exists():
            finalize(raw, source, alpha, rect, w, h, duration, fps, outdir / f"{name}.mp4")
            tiles.append((name.replace("_", " "), outdir / f"{name}.mp4"))
    prev_path.write_text(json.dumps({"source": str(a.clip), "size": [w, h], "rect": rect, "steps": results}, indent=2))

    if first_frame.exists():
        print(f"  {first_frame}")
    if tiles:
        grid = outdir / "grid.mp4"
        build_grid(tiles, 24, grid, tile_w=min(w, 1920 // len(tiles)) // 2 * 2)
        for t in (0.5, duration / 2, max(0.0, duration - 0.5)):
            png = outdir / f"still_{t:.1f}s.png"
            run(["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", str(grid), "-frames:v", "1", "-update", "1", str(png)])
            print(f"  {png}")
    print(f"\nall outputs in {outdir}/")


if __name__ == "__main__":
    main()
