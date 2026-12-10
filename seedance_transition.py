# /// script
# requires-python = ">=3.10"
# dependencies = ["fal-client>=0.5", "python-dotenv", "httpx"]
# ///
"""Generate a transition between two clips with Seedance 2.5 on OpenRouter.

The clips are passed as reference videos, in order, so the prompt can refer to
them as @video1 and @video2.

Usage:
    uv run seedance_transition.py inputs/<a>.mov inputs/<b>.mov --prompt-file <prompt>.txt
        [--size 1080x1920] [--duration 7] [--seed N] [--no-audio] [--force] [--dry-run]

OpenRouter only accepts public https:// URLs for reference videos, so the normalized
clips are uploaded to fal storage first (needs FAL_KEY as well as OPENROUTER_API_KEY).

Writes to outputs/<a>_to_<b>/seedance25_<size>_<duration>s/:
    video1.mp4, video2.mp4   normalized uploads (H.264, scaled and cropped to --size)
    prompt.txt               the prompt sent
    seedance25.mp4           generated video
    results.json             request, job id, timings, cost
An existing seedance25.mp4 is reused (no API cost) unless --force is given.
"""

import argparse
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import fal_client
import httpx
from dotenv import load_dotenv

API = "https://openrouter.ai/api/v1"
MODEL = "bytedance/seedance-2.5"


def run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)


def normalize(src: Path, dst: Path, w: int, h: int) -> None:
    # Scale to cover the target size, centre-crop, and keep only the main video and audio
    # streams (iPhone MOVs carry extra metadata and still-image streams).
    vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"
    run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
         "-vf", vf, "-c:v", "libx264", "-crf", "14", "-preset", "slow", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)])


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("video1", type=Path)
    p.add_argument("video2", type=Path)
    p.add_argument("--prompt-file", type=Path, required=True)
    p.add_argument("--size", default="1080x1920", help="WIDTHxHEIGHT (default 1080x1920)")
    p.add_argument("--duration", type=int, default=7, help="seconds, 4-30 (default 7)")
    p.add_argument("--seed", type=int)
    p.add_argument("--no-audio", action="store_true", help="send generate_audio=false")
    p.add_argument("--out", type=Path, help="output dir (default outputs/<a>_to_<b>/seedance25_<size>_<dur>s)")
    p.add_argument("--force", action="store_true", help="regenerate even if the output exists")
    p.add_argument("--dry-run", action="store_true", help="print the request without uploading or calling the API")
    a = p.parse_args()

    w, h = (int(v) for v in a.size.lower().split("x"))
    g = math.gcd(w, h)
    prompt = a.prompt_file.read_text().strip()
    out = a.out or Path("outputs") / f"{a.video1.stem}_to_{a.video2.stem}" / f"seedance25_{w}x{h}_{a.duration}s"
    final = out / "seedance25.mp4"

    body = {"model": MODEL, "prompt": prompt, "duration": a.duration,
            "size": f"{w}x{h}", "aspect_ratio": f"{w // g}:{h // g}"}
    if a.seed is not None:
        body["seed"] = a.seed
    if a.no_audio:
        body["generate_audio"] = False

    if a.dry_run:
        print(json.dumps({**body, "input_references": ["<video1 url>", "<video2 url>"]}, indent=2))
        return
    if final.exists() and not a.force:
        print(f"{final} exists; pass --force to regenerate")
        return

    load_dotenv()
    or_key = os.environ.get("OPENROUTER_API_KEY") or sys.exit("Set OPENROUTER_API_KEY in .env")
    fal_key = os.environ.get("FAL_KEY") or os.environ.get("FAL_API_KEY") or sys.exit("Set FAL_KEY in .env")
    os.environ["FAL_KEY"] = fal_key

    out.mkdir(parents=True, exist_ok=True)
    (out / "prompt.txt").write_text(prompt + "\n")
    urls = []
    for i, src in enumerate([a.video1, a.video2], 1):
        norm = out / f"video{i}.mp4"
        print(f"normalizing {src} -> {norm}", flush=True)
        normalize(src, norm, w, h)
        print(f"uploading {norm.name} to fal storage", flush=True)
        urls.append(fal_client.upload_file(str(norm)))
    body["input_references"] = [{"type": "video_url", "video_url": {"url": u}} for u in urls]

    headers = {"Authorization": f"Bearer {or_key}"}
    t0 = time.time()
    with httpx.Client(timeout=120, headers=headers) as http:
        r = http.post(f"{API}/videos", json=body)
        if r.status_code >= 400:
            sys.exit(f"submit failed: HTTP {r.status_code}: {r.text}")
        job = r.json()
        job_id = job["id"]
        print(f"submitted job {job_id}", flush=True)
        poll = job.get("polling_url") or f"{API}/videos/{job_id}"
        if poll.startswith("/"):
            poll = "https://openrouter.ai" + poll

        last = None
        while True:
            time.sleep(15)
            r = http.get(poll)
            if r.status_code >= 400:
                print(f"poll HTTP {r.status_code}: {r.text[:200]}", flush=True)
                continue
            job = r.json()
            status = job.get("status")
            line = f"{status} {job.get('progress', '')} {job.get('status_detail', '')}".strip()
            if line != last:
                print(f"[{time.time() - t0:5.0f}s] {line}", flush=True)
                last = line
            if status in ("completed", "failed", "cancelled", "expired"):
                break

        result = {"model": MODEL, "job_id": job_id, "generation_id": job.get("generation_id"),
                  "status": status, "error": job.get("error"), "usage": job.get("usage"),
                  "elapsed_s": round(time.time() - t0, 1),
                  "request": {k: v for k, v in body.items() if k not in ("prompt", "input_references")},
                  "inputs": [str(a.video1), str(a.video2)]}
        (out / "results.json").write_text(json.dumps(result, indent=2) + "\n")
        if status != "completed":
            sys.exit(f"job {status}: {job.get('error')}")

        r = http.get(f"{API}/videos/{job_id}/content", params={"index": 0}, follow_redirects=True)
        r.raise_for_status()
        final.write_bytes(r.content)

    cost = (job.get("usage") or {}).get("cost")
    print(f"wrote {final} ({len(r.content) / 1e6:.1f} MB) in {result['elapsed_s']:.0f}s, cost ${cost}")


if __name__ == "__main__":
    main()
