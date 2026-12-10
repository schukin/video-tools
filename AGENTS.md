# AGENTS.md

Small Python scripts for comparing AI video processing models (frame interpolation, upscaling) hosted on fal.ai.

## Layout

- `interp_compare.py` — 30→60 fps interpolation: RIFE vs Topaz (Apollo, Chronos). Builds labeled 2x2 comparison grids.
- `upscale_compare.py` — upscaling: Topaz Proteus vs SeedVR2 vs plain Lanczos. Reuses helpers (`build_grid`, `label_png`, `probe`, `run`) from `interp_compare.py`.
- `reframe_compare.py` — landscape→portrait outpainting: Luma Ray 3.2 vs MiniMax H3 Max vs LTX-2.3 Reframe, plus a non-AI blurred-fill baseline. `--dry-run` prints requests and estimated cost without calling fal.
- `reframe_guided.py` — reframe guided by a photo (e.g. one showing the cropped-off feet). Places the source on the taller canvas (`--place`), builds a first frame with `--frame-model` (`bria_expand` keeps original pixels exactly and blends best; `kontext_inpaint` takes the photo as reference but leaves seams; `nano_banana` re-poses the scene, so it doesn't line up), then runs Wan VACE 14B (mask + that first frame + the photo, 720p) and Luma Ray 3.2 (`source_position`, prompt only). Original pixels are pasted back over the source area. Scene/clothing prompt comes from `--prompt-file` in `outputs/`.
- `seedance_transition.py` — generates a transition between two clips with Seedance 2.5 on OpenRouter (`OPENROUTER_API_KEY`). The clips go in as reference videos `@video1` and `@video2`, and the prompt comes from `--prompt-file`; keep prompt files in `outputs/`, since they describe private media. OpenRouter only takes public https URLs, so the clips are uploaded to fal storage first.
- `video_info_comment.py` — writes each video's resolution and frame rate (e.g. `1920×1080 · 29.97 fps`) into its Finder comment, so Finder's Comments column and Get Info show it. `--install-agent inputs outputs` installs a launchd agent (`~/Library/LaunchAgents/local.video-tools.video-info-comment.plist`, log in `~/Library/Logs/video-info-comment.log`) that keeps those folders tagged automatically, checking once a minute; it runs this repo's copy of the script directly, so re-run `--install-agent` if the repo moves, and `--uninstall-agent` removes it. Stdlib-only and Python 3.9 compatible, because the agent and the Quick Action use macOS's `/usr/bin/python3`.
- `export_frame.swift` — exports a video's first or last frame as a PNG next to the video (`<name> first frame.png`). Uses AVFoundation so rotation, HDR tone mapping and color profiles match QuickTime; requests exact frame times (any tolerance snaps to keyframes and returns the wrong frame).
- `quick_actions.py` — installs the Finder Quick Actions (right-click a video > Quick Actions): Add Video Info, Export First Frame, Export Last Frame. Each workflow in `~/Library/Services` runs a copy bundled inside it, so re-run `uv run quick_actions.py` after editing `video_info_comment.py` or `export_frame.swift`. `--uninstall` removes them.
- `inputs/` — source photos/videos. **Local only, git-ignored.**
- `outputs/` — generated renders and `results.json` files. **Local only, git-ignored.**
- `.env` — holds `FAL_KEY` (or `FAL_API_KEY`) and `OPENROUTER_API_KEY`. **Never commit, print, or log it.**

## Running

Scripts use PEP 723 inline dependencies, so run them with `uv`:

```bash
uv run interp_compare.py inputs/<clip>.mov --fps 60
```

```bash
uv run upscale_compare.py outputs/<clip>/<variant>.mp4 --size 1080x1920
```

```bash
uv run video_info_comment.py --install-agent inputs outputs
```

Requires `ffmpeg`/`ffprobe` on PATH. Existing variant outputs are reused (no API cost) unless `--force` is passed — prefer reusing outputs, since every model call costs money.

## Privacy — this repo is public

The GitHub repo is public. The media in `inputs/` and `outputs/` are Dave's private photos and videos.

- Never commit anything from `inputs/` or `outputs/`, and never `git add -f` them.
- Don't put details about the private media into committed files, commit messages, or PR text: no real filenames, clip names, descriptions of who/what/where is in a clip, timestamps, locations, metadata, screenshots, or excerpts of `results.json`. Use generic placeholders like `inputs/<clip>.mov` in docs and examples.
- Keep hardcoded paths out of code; take them as arguments.
- Before every commit, check `git status` and `git diff --cached` to confirm only code/docs are staged.

## Git workflow

- Commit and push after each turn of completed work (`git push` to `origin`).
- Imperative commit messages, e.g. `Add upscale comparison script`.
- `.gitignore` covers `.env`, `.DS_Store`, `inputs/`, `outputs/` — keep it that way.
