"""Replay flight folders without rendering, uploading, moving files or reading upload state."""
import argparse
from pathlib import Path

from fpv_uploader.config import Config
from fpv_uploader.errors import FpvError
from fpv_uploader.flightdata import load_flights
from fpv_uploader.media import resolve_binaries
from fpv_uploader.sources import discover
from fpv_uploader.sync import SyncError, compute_flow, find_clock, video_frame_times


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs="+", type=Path, help="directories containing flight folders")
    parser.add_argument("--mismatches", action="store_true", help="also try every video with every other session's logs")
    args = parser.parse_args()
    ffmpeg, ffprobe = resolve_binaries(Config())
    sessions = []
    for root in dict.fromkeys(path.resolve() for path in args.roots):
        sources, _ = discover(Config(videos_dir=root))
        sessions.extend(s for s in sources if s.logs)
    if not sessions:
        parser.error("No flight folders found.")
    if args.mismatches and len(sessions) < 2:
        parser.error("Comparing sessions requires at least two flight folders.")

    # Keep only the small motion arrays between sessions. Decode each video and log file once.
    flows = {}
    for source in sessions:
        print(f"Reading {source.video}", flush=True)
        pts = video_frame_times(ffprobe, source.video)
        flows[source.video] = compute_flow(ffmpeg, source.video, pts)

    matched = rejected = comparisons = 0
    for source in sessions:
        print(f"Checking {source.video}", flush=True)
        flights = load_flights(source.logs)
        try:
            find_clock(flows[source.video], flights)
        except SyncError as exc:
            print(f"  FAILED to match {source.video} to its logs. {exc}")
        else:
            matched += 1
        if args.mismatches:
            for video, flow in flows.items():
                if video == source.video:
                    continue
                comparisons += 1
                try:
                    find_clock(flow, flights, out=lambda _: None)
                except SyncError:
                    rejected += 1
                else:
                    print(f"  FALSE MATCH between {video} and logs in {source.folder}")

    print(f"Matched {matched}/{len(sessions)} sessions. Rejected {rejected}/{comparisons} mismatched pairs.")
    return int(matched != len(sessions) or rejected != comparisons)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except FpvError as exc:
        raise SystemExit(str(exc)) from exc
