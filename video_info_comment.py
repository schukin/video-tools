#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Write each video's resolution and frame rate into its Finder comment.

Finder can't add custom columns, but it can show a Comments column. After
running this, turn on View > Show View Options > Comments to see something
like "1920×1080 · 29.97 fps" next to every video in a folder. The comment
also appears in Get Info and is searchable with Spotlight.

    uv run video_info_comment.py <video-or-folder> [...]
    uv run video_info_comment.py --install-quick-action
    uv run video_info_comment.py --install-agent <folder> [...]
    uv run video_info_comment.py --uninstall-agent

Re-running replaces the earlier info instead of stacking it; any other
comment text is kept. The Quick Action adds "Add Video Info" to Finder's
right-click > Quick Actions menu for videos.

--install-agent keeps the given folders (and their subfolders) tagged
automatically: a launchd agent runs this script when a folder changes and
once a minute, with --only-changed so files already done are skipped.
There is one agent; installing again replaces its folder list.

Stdlib only and Python 3.9 compatible, because the Quick Action runs it with
macOS's built-in /usr/bin/python3. Needs ffprobe (Homebrew is fine).
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".avi", ".mkv", ".mts", ".m2ts", ".webm", ".3gp", ".mxf"}
# Matches the info this script writes, so a re-run replaces it in place.
INFO_RE = re.compile(r"\d+×\d+ · [\d.]+ fps")
# Quick Actions run with a minimal PATH, so also look where Homebrew installs.
EXTRA_PATHS = ["/opt/homebrew/bin", "/usr/local/bin"]

QUICK_ACTION_NAME = "Add Video Info"
SERVICES_DIR = Path.home() / "Library" / "Services"

AGENT_LABEL = "local.video-tools.video-info-comment"
AGENT_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
AGENT_LOG = Path.home() / "Library" / "Logs" / "video-info-comment.log"
AGENT_INTERVAL = 60  # seconds between sweeps; catches new files in subfolders
# --only-changed remembers each file's (mtime, size) here and skips files that
# match, so the agent's sweeps cost almost nothing once everything is tagged.
STATE_FILE = Path.home() / "Library" / "Caches" / "video-tools" / "video_info_comment.json"
# Leave files alone until they've stopped changing, so renders still being
# written aren't probed half-finished.
SETTLE_SECONDS = 30

GET_COMMENT = """on run argv
tell application "Finder" to return comment of (POSIX file (item 1 of argv) as alias)
end run"""
SET_COMMENT = """on run argv
tell application "Finder" to set comment of (POSIX file (item 1 of argv) as alias) to (item 2 of argv)
end run"""
NOTIFY = """on run argv
display notification (item 2 of argv) with title (item 1 of argv)
end run"""


class VideoInfoError(Exception):
    pass


class FinderError(VideoInfoError):
    """Couldn't talk to Finder (e.g. no permission). Worth retrying later."""


def find_tool(name: str) -> str:
    path = shutil.which(name) or shutil.which(name, path=os.pathsep.join(EXTRA_PATHS))
    if not path:
        raise VideoInfoError(f"{name} not found (install ffmpeg, e.g. `brew install ffmpeg`)")
    return path


def parse_rate(rate: str | None) -> float | None:
    if not rate or rate == "0/0":
        return None
    num, _, den = rate.partition("/")
    try:
        value = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return None
    return value if value > 0 else None


def pick_fps(r_rate: float | None, avg_rate: float | None) -> float | None:
    """Prefer the nominal rate when the measured average agrees with it.

    Phone footage is often slightly variable, and a short clip missing a
    single frame averages noticeably low (a 2 s, 30 fps clip with 59 frames
    reads as 29.5); r_frame_rate gives the clean nominal value. 29.97 vs 30
    stays distinct because r_frame_rate itself is exact (30000/1001 vs 30/1).
    When the two disagree a lot (e.g. r_frame_rate is a container timebase
    like 600), trust the average.
    """
    if r_rate and avg_rate and r_rate <= 240 and abs(avg_rate - r_rate) / r_rate < 0.03:
        return r_rate
    return avg_rate or r_rate


def format_fps(fps: float) -> str:
    if abs(fps - round(fps)) < 0.01:
        return str(int(round(fps)))
    return f"{fps:.2f}"


def probe(path: Path, ffprobe: str) -> str:
    """Return e.g. '1080×1920 · 30 fps', using display (rotated) dimensions."""
    result = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries",
         "stream=width,height,avg_frame_rate,r_frame_rate:stream_side_data=rotation:stream_tags=rotate",
         "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    streams = json.loads(result.stdout or "{}").get("streams") or []
    if result.returncode != 0 or not streams:
        raise VideoInfoError("no video stream found")
    stream = streams[0]
    width, height = stream.get("width"), stream.get("height")
    if not width or not height:
        raise VideoInfoError("couldn't read resolution")

    rotation = stream.get("tags", {}).get("rotate", 0)
    for side_data in stream.get("side_data_list", []):
        rotation = side_data.get("rotation", rotation)
    if int(float(rotation)) % 180 != 0:
        width, height = height, width

    fps = pick_fps(parse_rate(stream.get("r_frame_rate")), parse_rate(stream.get("avg_frame_rate")))
    if not fps:
        raise VideoInfoError("couldn't read frame rate")
    return f"{width}×{height} · {format_fps(fps)} fps"


def osascript(script: str, *args: str) -> str:
    result = subprocess.run(["osascript", "-e", script, *args], capture_output=True, text=True)
    if result.returncode != 0:
        err = result.stderr.strip()
        if "-1743" in err or "Not authorized" in err:
            raise FinderError(
                "not allowed to control Finder — enable it in System Settings > "
                "Privacy & Security > Automation")
        raise FinderError(err or "osascript failed")
    return result.stdout.rstrip("\n")


def merge_comment(existing: str, info: str) -> str:
    if INFO_RE.search(existing):
        return INFO_RE.sub(info, existing, count=1)
    if existing.strip():
        return f"{info} — {existing}"
    return info


def collect(paths: list[Path], recursive: bool) -> list[Path]:
    videos: list[Path] = []
    for path in paths:
        if path.is_dir():
            children = path.rglob("*") if recursive else path.iterdir()
            videos.extend(sorted(
                p for p in children
                if p.is_file() and p.suffix.lower() in VIDEO_EXTS and not p.name.startswith(".")))
        else:
            videos.append(path)
    return videos


def load_state() -> dict[str, list[int]]:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict[str, list[int]]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=0, sort_keys=True))
    tmp.replace(STATE_FILE)


def tag(videos: list[Path], dry_run: bool, only_changed: bool = False) -> tuple[list[str], list[str]]:
    """Return (info written per successful video, error messages).

    With only_changed, skip videos whose (mtime, size) match the last run and
    videos modified in the last SETTLE_SECONDS; results are remembered in
    STATE_FILE. Probe failures are remembered too (so a broken file isn't
    retried every sweep), but Finder failures aren't, so they get retried.
    """
    ffprobe = find_tool("ffprobe")
    state = load_state() if only_changed else {}
    done: list[str] = []
    errors: list[str] = []
    for video in videos:
        key = str(video.resolve())
        try:
            if not video.is_file():
                raise VideoInfoError("not a file")
            st = video.stat()
            signature = [st.st_mtime_ns, st.st_size]
            if only_changed:
                if state.get(key) == signature or time.time() - st.st_mtime < SETTLE_SECONDS:
                    continue
            info = probe(video, ffprobe)
            if not dry_run:
                osascript(SET_COMMENT, key, merge_comment(osascript(GET_COMMENT, key), info))
            print(f"{video}: {info}" if only_changed else f"{video.name}: {info}", flush=True)
            done.append(info)
        except FinderError as e:
            print(f"{video.name}: error: {e}", file=sys.stderr, flush=True)
            errors.append(f"{video.name}: {e}")
            continue
        except VideoInfoError as e:
            print(f"{video.name}: error: {e}", file=sys.stderr, flush=True)
            errors.append(f"{video.name}: {e}")
        if only_changed and not dry_run and video.is_file():
            state[key] = signature

    if only_changed and not dry_run:
        save_state({k: v for k, v in state.items() if os.path.exists(k)})
    return done, errors


def install_agent(folders: list[Path]) -> None:
    """Install (or replace) the launchd agent that keeps folders tagged."""
    dirs = [str(f.resolve()) for f in folders]
    for d in dirs:
        if not os.path.isdir(d):
            raise VideoInfoError(f"not a folder: {d}")
    agent = {
        "Label": AGENT_LABEL,
        "ProgramArguments": ["/usr/bin/python3", str(Path(__file__).resolve()),
                             "--only-changed", "--recursive", *dirs],
        "WatchPaths": dirs,  # fires on top-level changes; subfolders wait for the sweep
        "StartInterval": AGENT_INTERVAL,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "StandardOutPath": str(AGENT_LOG),
        "StandardErrorPath": str(AGENT_LOG),
    }
    uninstall_agent(quiet=True)
    AGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
    AGENT_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(AGENT_PLIST, "wb") as f:
        plistlib.dump(agent, f)
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(AGENT_PLIST)], check=True)


def uninstall_agent(quiet: bool = False) -> None:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{AGENT_LABEL}"],
                   capture_output=True, check=False)
    if AGENT_PLIST.exists():
        AGENT_PLIST.unlink()
    elif not quiet:
        print("No agent installed.")


def install_quick_action() -> Path:
    """Write an Automator Quick Action that runs a bundled copy of this script."""
    workflow = SERVICES_DIR / f"{QUICK_ACTION_NAME}.workflow"
    contents = workflow / "Contents"
    script = contents / "Resources" / Path(__file__).name
    if workflow.exists():
        shutil.rmtree(workflow)
    script.parent.mkdir(parents=True)
    shutil.copy2(__file__, script)

    info_plist = {
        "NSServices": [{
            "NSBackgroundColorName": "background",
            "NSIconName": "NSActionTemplate",
            "NSMenuItem": {"default": QUICK_ACTION_NAME},
            "NSMessage": "runWorkflowAsService",
            "NSRequiredContext": {"NSApplicationIdentifier": "com.apple.finder"},
            "NSSendFileTypes": ["public.movie"],
        }],
    }
    command = f"/usr/bin/python3 {shlex.quote(str(script))} --notify \"$@\""
    string_list = {"Container": "List", "Types": ["com.apple.cocoa.string"]}

    def arg(index: int, name: str, default):
        return {"default value": default, "name": name, "required": "0",
                "type": "0", "uuid": str(index)}

    finder = "/System/Library/CoreServices/Finder.app"
    action_bundle = "/System/Library/Automator/Run Shell Script.action"
    document = {
        "AMApplicationBuild": "534",
        "AMApplicationVersion": "2.10",
        "AMDocumentVersion": "2",
        "actions": [{
            "action": {
                "AMAccepts": {**string_list, "Optional": True},
                "AMActionVersion": "2.0.3",
                "AMApplication": ["Automator"],
                "AMParameterProperties": {k: {} for k in (
                    "COMMAND_STRING", "CheckedForUserDefaultShell", "inputMethod", "shell", "source")},
                "AMProvides": string_list,
                "ActionBundlePath": action_bundle,
                "ActionName": "Run Shell Script",
                "ActionParameters": {
                    "COMMAND_STRING": command,
                    "CheckedForUserDefaultShell": True,
                    "inputMethod": 1,  # pass input as arguments
                    "shell": "/bin/zsh",
                    "source": "",
                },
                "BundleIdentifier": "com.apple.RunShellScript",
                "CFBundleVersion": "2.0.3",
                "CanShowSelectedItemsWhenRun": False,
                "CanShowWhenRun": True,
                "Category": ["AMCategoryUtilities"],
                "Class Name": "RunShellScriptAction",
                "InputUUID": str(uuid.uuid4()).upper(),
                "Keywords": ["Shell", "Script", "Command", "Run", "Unix"],
                "OutputUUID": str(uuid.uuid4()).upper(),
                "UUID": str(uuid.uuid4()).upper(),
                "UnlocalizedApplications": ["Automator"],
                "arguments": {
                    "0": arg(0, "inputMethod", 0),
                    "1": arg(1, "CheckedForUserDefaultShell", False),
                    "2": arg(2, "source", ""),
                    "3": arg(3, "COMMAND_STRING", ""),
                    "4": arg(4, "shell", "/bin/sh"),
                },
                "conversionLabel": 0,
                "isViewVisible": 1,
                "location": "309.000000:305.000000",
                "nibPath": f"{action_bundle}/Contents/Resources/Base.lproj/main.nib",
            },
            "isViewVisible": 1,
        }],
        "connectors": {},
        "workflowMetaData": {
            "applicationBundleID": "com.apple.finder",
            "applicationBundleIDsByPath": {finder: "com.apple.finder"},
            "applicationPath": finder,
            "applicationPaths": [finder],
            "inputTypeIdentifier": "com.apple.Automator.fileSystemObject.movie",
            "outputTypeIdentifier": "com.apple.Automator.nothing",
            "presentationMode": 15,
            "processesInput": False,
            "serviceApplicationBundleID": "com.apple.finder",
            "serviceApplicationPath": finder,
            "serviceInputTypeIdentifier": "com.apple.Automator.fileSystemObject.movie",
            "serviceOutputTypeIdentifier": "com.apple.Automator.nothing",
            "serviceProcessesInput": False,
            "systemImageName": "NSActionTemplate",
            "useAutomaticInputType": False,
            "workflowTypeIdentifier": "com.apple.Automator.servicesMenu",
        },
    }
    with open(contents / "Info.plist", "wb") as f:
        plistlib.dump(info_plist, f)
    with open(contents / "document.wflow", "wb") as f:
        plistlib.dump(document, f)

    # New services start hidden; enable it in the right-click Quick Actions
    # menu, the Finder preview pane and the Services menu (what Automator
    # does when you save a Quick Action).
    modes = "".join(f"<key>{mode}</key><{'true' if on else 'false'}/>" for mode, on in (
        ("ContextMenu", True), ("FinderPreview", True), ("ServicesMenu", True), ("TouchBar", False)))
    subprocess.run(
        ["defaults", "write", "pbs", "NSServicesStatus", "-dict-add",
         # defaults parses the key as plist text; quote it so "(null)" stays literal.
         f'"(null) - {QUICK_ACTION_NAME} - runWorkflowAsService"',
         f"<dict><key>presentation_modes</key><dict>{modes}</dict></dict>"],
        check=True)
    subprocess.run(["/System/Library/CoreServices/pbs", "-update"], check=False)
    return workflow


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("paths", nargs="*", type=Path, help="videos, or folders of videos")
    parser.add_argument("-r", "--recursive", action="store_true", help="include subfolders")
    parser.add_argument("-n", "--dry-run", action="store_true", help="print info without writing comments")
    parser.add_argument("--notify", action="store_true", help="show a notification when done (used by the Quick Action)")
    parser.add_argument("--only-changed", action="store_true",
                        help="skip videos unchanged since the last --only-changed run (used by the agent)")
    parser.add_argument("--install-quick-action", action="store_true",
                        help=f"install the '{QUICK_ACTION_NAME}' Finder Quick Action")
    parser.add_argument("--install-agent", action="store_true",
                        help="keep the given folders (recursively) tagged automatically in the background")
    parser.add_argument("--uninstall-agent", action="store_true", help="stop and remove the background agent")
    args = parser.parse_args()

    if args.install_quick_action:
        print(f"Installed {install_quick_action()}")
        print("Right-click a video in Finder > Quick Actions > Add Video Info.")
        return 0
    if args.uninstall_agent:
        uninstall_agent()
        return 0
    if not args.paths:
        parser.error("give at least one video or folder")
    if args.install_agent:
        try:
            install_agent(args.paths)
        except VideoInfoError as e:
            parser.error(str(e))
        print(f"Installed {AGENT_PLIST}")
        print(f"Watching {', '.join(str(p.resolve()) for p in args.paths)} (log: {AGENT_LOG})")
        return 0

    try:
        videos = collect(args.paths, args.recursive)
        done, errors = tag(videos, args.dry_run, args.only_changed)
    except VideoInfoError as e:
        done, errors = [], [str(e)]
        print(f"error: {e}", file=sys.stderr)

    if args.notify:
        if errors:
            body = f"{len(errors)} failed. {errors[0]}"
        elif len(done) == 1:
            body = done[0]
        else:
            body = f"Added to {len(done)} videos"
        try:
            osascript(NOTIFY, "Video Info", body)
        except VideoInfoError:
            pass
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
