"""Parse command-line options and dispatch to the uploader's entry points."""

import argparse
import sys
import traceback
from pathlib import Path

from . import pipeline
from .config import load_config
from .console import progress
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

    importer = commands.add_parser("import", help="Import a flight's SD card video and blackbox logs.")
    importer.add_argument("--keep", action="store_true", help="Keep the SD card video and the drone's blackbox flash intact.")
    importer.add_argument("--port", metavar="PORT", help="Drone serial port (auto-detected if omitted).")
    importer.add_argument("--sd", type=Path, metavar="PATH", help="SD card root path (auto-detected if omitted).")

    auth = commands.add_parser("auth", help="Authorize access to YouTube.")
    playlists = commands.add_parser("playlists", help="List YouTube playlists.")
    tui = commands.add_parser("tui", help="Open the interactive menu.")
    for command in (run, render, publish, importer, sync, auth, playlists, tui):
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
                return pipeline.render(cfg, force=args.force, state_path=args.state, progress=progress)
            if args.command == "publish":
                return pipeline.publish(cfg, unlisted=args.unlisted, state_path=args.state)
            return pipeline.run(cfg, unlisted=args.unlisted, state_path=args.state, progress=progress)
        if args.command == "import":
            from .importer import run_import

            run_import(cfg, keep=args.keep, port=args.port, card=args.sd, progress=progress)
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
