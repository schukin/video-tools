# AGENTS.md

Small Python scripts for comparing AI video processing models (frame interpolation, upscaling) hosted on fal.ai.

## Layout

- `interp_compare.py` — 30→60 fps interpolation: RIFE vs Topaz (Apollo, Chronos). Builds labeled 2x2 comparison grids.
- `upscale_compare.py` — upscaling: Topaz Proteus vs SeedVR2 vs plain Lanczos. Reuses helpers (`build_grid`, `label_png`, `probe`, `run`) from `interp_compare.py`.
- `reframe_compare.py` — landscape→portrait outpainting: Luma Ray 3.2 vs MiniMax H3 Max vs LTX-2.3 Reframe, plus a non-AI blurred-fill baseline. `--dry-run` prints requests and estimated cost without calling fal.
- `video_info_comment.py` — writes each video's resolution and frame rate (e.g. `1920×1080 · 29.97 fps`) into its Finder comment, so Finder's Comments column and Get Info show it. `--install-quick-action` adds an "Add Video Info" right-click Quick Action that runs a bundled copy. `--install-agent inputs outputs` installs a launchd agent (`~/Library/LaunchAgents/local.video-tools.video-info-comment.plist`, log in `~/Library/Logs/video-info-comment.log`) that keeps those folders tagged automatically; it runs this repo's copy of the script directly, so re-run `--install-agent` if the repo moves, and `--uninstall-agent` removes it. Stdlib-only and Python 3.9 compatible, because both use macOS's `/usr/bin/python3`; after editing the script, re-run `--install-quick-action` to update the Quick Action's bundled copy.
- `inputs/` — source photos/videos. **Local only, git-ignored.**
- `outputs/` — generated renders and `results.json` files. **Local only, git-ignored.**
- `.env` — holds `FAL_KEY` (or `FAL_API_KEY`). **Never commit, print, or log it.**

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
