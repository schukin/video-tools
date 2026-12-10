#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Install this repo's Finder Quick Actions (right-click a video > Quick Actions).

    uv run quick_actions.py              install or update all of them
    uv run quick_actions.py --uninstall  remove them

- Add Video Info: writes resolution and fps into the Finder comment
  (video_info_comment.py).
- Export First Frame / Export Last Frame: saves "<name> first frame.png" /
  "<name> last frame.png" next to the video (export_frame.swift).

Each Quick Action is an Automator workflow in ~/Library/Services that runs a
copy of its tool bundled inside the workflow, so re-run this after changing
video_info_comment.py or export_frame.swift. Needs Xcode (for swiftc).
"""
from __future__ import annotations

import argparse
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent
SERVICES_DIR = Path.home() / "Library" / "Services"
MOVIES = ["public.movie"]

INFO_ACTION = "Add Video Info"
FIRST_FRAME_ACTION = "Export First Frame"
LAST_FRAME_ACTION = "Export Last Frame"
ALL_ACTIONS = [INFO_ACTION, FIRST_FRAME_ACTION, LAST_FRAME_ACTION]


def workflow_path(name: str) -> Path:
    return SERVICES_DIR / f"{name}.workflow"


def resources(name: str) -> Path:
    return workflow_path(name) / "Contents" / "Resources"


def notify_on_failure(title: str, command: str) -> str:
    """Shell snippet: run command; if it fails, show its error as a notification."""
    notify = ("osascript -e 'on run argv' "
              "-e 'display notification (item 2 of argv) with title (item 1 of argv)' "
              "-e 'end run'")
    return (f'out=$({command} 2>&1) || {notify} {shlex.quote(title)} '
            '"$(printf %s "$out" | tail -n 1)"')


def write_workflow(name: str, command: str, file_types: list[str]) -> Path:
    """Write an Automator Quick Action that runs `command` (zsh) on the selected files.

    Files are passed as arguments ("$@"). Mirrors what Automator saves for a
    "Run Shell Script" Quick Action, then enables it in Finder's menus.
    """
    workflow = workflow_path(name)
    contents = workflow / "Contents"
    contents.mkdir(parents=True, exist_ok=True)

    info_plist = {
        "NSServices": [{
            "NSBackgroundColorName": "background",
            "NSIconName": "NSActionTemplate",
            "NSMenuItem": {"default": name},
            "NSMessage": "runWorkflowAsService",
            "NSRequiredContext": {"NSApplicationIdentifier": "com.apple.finder"},
            "NSSendFileTypes": file_types,
        }],
    }
    string_list = {"Container": "List", "Types": ["com.apple.cocoa.string"]}

    def arg(index: int, arg_name: str, default):
        return {"default value": default, "name": arg_name, "required": "0",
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
         f'"(null) - {name} - runWorkflowAsService"',
         f"<dict><key>presentation_modes</key><dict>{modes}</dict></dict>"],
        check=True)
    return workflow


def fresh(name: str) -> Path:
    """Remove any old copy of the workflow and return its (new) Resources dir."""
    if workflow_path(name).exists():
        shutil.rmtree(workflow_path(name))
    res = resources(name)
    res.mkdir(parents=True)
    return res


def install_info_action() -> None:
    script = fresh(INFO_ACTION) / "video_info_comment.py"
    shutil.copy2(REPO / "video_info_comment.py", script)
    # The script shows its own notification (success or failure).
    write_workflow(INFO_ACTION, f'/usr/bin/python3 {shlex.quote(str(script))} --notify "$@"', MOVIES)


def install_frame_actions() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        binary = Path(tmp) / "export_frame"
        subprocess.run(["xcrun", "swiftc", "-O", str(REPO / "export_frame.swift"), "-o", str(binary)],
                       check=True)
        for name, which in ((FIRST_FRAME_ACTION, "first"), (LAST_FRAME_ACTION, "last")):
            installed = fresh(name) / "export_frame"
            shutil.copy2(binary, installed)
            command = notify_on_failure(name, f'{shlex.quote(str(installed))} {which} "$@"')
            write_workflow(name, command, MOVIES)


def refresh_services() -> None:
    subprocess.run(["/System/Library/CoreServices/pbs", "-update"], check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--uninstall", action="store_true", help="remove the Quick Actions")
    args = parser.parse_args()

    if args.uninstall:
        for name in ALL_ACTIONS:
            if workflow_path(name).exists():
                shutil.rmtree(workflow_path(name))
                print(f"Removed {workflow_path(name)}")
        refresh_services()
        return 0

    install_info_action()
    install_frame_actions()
    refresh_services()
    for name in ALL_ACTIONS:
        print(f"Installed {workflow_path(name)}")
    print("Right-click a video in Finder > Quick Actions.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
