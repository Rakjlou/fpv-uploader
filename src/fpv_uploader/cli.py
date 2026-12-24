"""Parse command-line options and dispatch to the uploader's entry points."""

import argparse
import re
import shlex
import subprocess
import sys
import traceback
from collections.abc import Iterable
from itertools import chain
from pathlib import Path

from . import pipeline
from .config import Config, load_config
from .console import ConsoleObserver, ImportConsole
from .errors import FpvError
from .media import resolve_ffprobe
from .tracks import sync_tracks
from .youtube import connect


def _print_playlists(playlists: list[dict[str, str | int]]) -> None:
    rows = [("ID", "Title", "Visibility", "Video count")]
    rows.extend(
        (str(item["id"]), str(item["title"]), str(item["privacyStatus"]), str(item.get("itemCount", "—")))
        for item in playlists
    )
    id_width, title_width, privacy_width, count_width = (max(map(len, col)) for col in zip(*rows))
    for playlist_id, title, privacy, count in rows:
        print(f"{playlist_id:<{id_width}}  {title:<{title_width}}  {privacy:<{privacy_width}}  {count:>{count_width}}")


def link_command(folder: str, config: Path | None = None) -> str:
    args = ["fpv-uploader", "link", folder]
    if config is not None and config != Path("config.yaml"):
        args.extend(("--config", str(config)))
    return subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)


def _link_assignments(args: list[str]) -> Iterable[tuple[str, Iterable[int]]]:
    for arg in args:
        name, _, selection = arg.rpartition("=")
        if not name or not selection:
            raise FpvError(f"Invalid assignment {arg!r}. Use VIDEO=1-3,5 or VIDEO=none.")
        ranges = []
        for item in (() if selection.casefold() == "none" else selection.split(",")):
            try:
                match = re.fullmatch(r"([0-9]+)(?:-([0-9]+))?", item)
                if match:
                    first, last = map(int, match.groups(match[1]))
                    if first <= last:
                        ranges.append(range(first, last + 1))
                        continue
            except ValueError:
                pass
            raise FpvError(f"Invalid log number or range {item!r} in {arg!r}.")
        yield name, chain.from_iterable(ranges)


def _link(cfg: Config, folder: Path, assignments: list[str]) -> None:
    from .link import apply_links, inspect_folder

    if assignments:
        result = apply_links(cfg, folder, list(_link_assignments(assignments)))
        for target in result.folders:
            print(f"Created {target}")
        print(f"Archived the complete dump in {result.archive}")
        print(f"Logs linked to no video: {', '.join(map(str, result.unlinked)) or 'none'}")
    else:
        videos, logs = inspect_folder(cfg, folder)
        print("Videos")
        for video in videos:
            print(f"    {video.path.name}: {video.duration:.2f} s")
        print("Blackbox logs")
        for log in logs:
            throttle = f", max throttle {log.max_throttle:.0%}" if log.max_throttle is not None else ""
            print(f"    {log.number}: power cycle {log.power_cycle}, {log.duration:.2f} s{throttle}")


def main(argv: list[str] | None = None) -> int:
    # Redirected output on Windows uses the ANSI code page by default.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(prog="fpv-uploader")
    parser.add_argument("--debug", action="store_true", help="Show the full traceback on error.")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Process FPV videos.")
    render = commands.add_parser("render", help="Render the videos to the output folder without uploading.")
    render.add_argument("--force", action="store_true", help="Render the videos again.")
    publish = commands.add_parser("publish", help="Upload finished renders and resume pending steps.")
    for command in (run, publish):
        command.add_argument("--unlisted", action="store_true")
    for command in (run, render, publish):
        command.add_argument("--state", type=Path, metavar="FILE")
        command.add_argument("--no-trim", action="store_true", help="Keep idle phases in flight folders.")

    tracks = commands.add_parser("tracks", help="Manage tracks.yaml.")
    track_commands = tracks.add_subparsers(dest="tracks_command", required=True)
    sync = track_commands.add_parser("sync", help="Add new tracks to tracks.yaml.")

    importer = commands.add_parser("import", help="Import DVR videos and blackbox logs.")
    importer.add_argument("--keep", action="store_true", help="Keep the videos and the drone's blackbox flash intact.")
    importer.add_argument("--no-blackbox", action="store_true", help="Import videos without connecting to the drone.")
    importer.add_argument("--port", metavar="PORT", help="Drone serial port (auto-detected if omitted).")
    importer.add_argument("--sd", type=Path, metavar="PATH", help="SD card root path (auto-detected if omitted).")

    link = commands.add_parser("link", help="List or link blackbox logs to videos in a flight folder.")
    link.add_argument("folder", type=Path, metavar="FOLDER", help="A path or a folder name in the videos folder.")
    link.add_argument("assignments", nargs="*", metavar="VIDEO=LOGS", help="Log numbers, ranges, or none for each video.")

    auth = commands.add_parser("auth", help="Authorize access to YouTube.")
    playlists = commands.add_parser("playlists", help="List YouTube playlists.")
    tui = commands.add_parser("tui", help="Open the interactive ground station.")
    for command in (run, render, publish, importer, link, sync, auth, playlists, tui):
        command.add_argument("--config", type=Path, default=Path("config.yaml"), metavar="FILE")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 1

    try:
        if args.command == "tui":
            from .tui import FpvUploaderApp

            FpvUploaderApp(args.config).run()
            return 0

        cfg = load_config(args.config)
        if args.command in ("run", "render", "publish"):
            if args.no_trim:
                cfg.trim_idle = False
            if args.command == "render":
                return pipeline.render(cfg, force=args.force, state_path=args.state, observer=ConsoleObserver())
            if args.command == "publish":
                return pipeline.publish(cfg, unlisted=args.unlisted, state_path=args.state, observer=ConsoleObserver())
            return pipeline.run(cfg, unlisted=args.unlisted, state_path=args.state, observer=ConsoleObserver())
        if args.command == "import":
            from .importer import run_import

            console = ImportConsole()
            result = run_import(cfg, keep=args.keep or not cfg.import_erase,
                                no_blackbox=args.no_blackbox, port=args.port, card=args.sd,
                                out=console.message, progress=lambda device: console.progress(device.value, "B"))
            if result.needs_link:
                command = link_command(result.folder.name, args.config)
                console.message(f"Link the blackbox logs to the videos. Run {command} to list them.")
            return 0
        if args.command == "link":
            _link(cfg, args.folder, args.assignments)
            return 0
        if args.command == "auth":
            print(f"Connected to channel: {connect(cfg).channel_title()}")
            return 0
        if args.command == "playlists":
            _print_playlists(connect(cfg).list_my_playlists())
            return 0

        added = sync_tracks(cfg, resolve_ffprobe(cfg))
        if not added:
            print("tracks.yaml is up to date")
        for track in added:
            note = " (unknown artist)" if track.artist == "Unknown" else ""
            print(f"{track.title} — {track.artist}{note}")
        return 0
    except FpvError as exc:
        if args.debug:
            traceback.print_exc()
        else:
            print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
