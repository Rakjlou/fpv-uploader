"""Render flights and save each YouTube step before moving the original media."""

import random
import shutil
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path

from . import youtube
from .config import Config, parse_title_number, render_chapter_title, render_description, render_title
from .console import ProgressFn, format_clock
from .errors import FpvError
from .media import is_hidden, resolve_binaries, video_duration
from .render import render_video
from .soundtrack import pick
from .sources import Source, discover, output_name
from .state import State, VideoRecord, file_sha256, load_state, save_state
from .tracks import load_tracks, validate_tracks

ProgressFactory = Callable[[str, str], ProgressFn]


def _save_state(path: Path, state: State) -> None:
    try:
        save_state(path, state)
    except OSError as exc:
        raise FpvError(f"Cannot write state file {path}: {exc}") from exc


def _free_destination(directory: Path, name: str) -> Path:
    destination = directory / name
    stem, suffix = Path(name).stem, Path(name).suffix
    number = 1
    while destination.exists() or destination.is_symlink():
        destination = directory / f"{stem} ({number}){suffix}"
        number += 1
    return destination


def _thumbnail_path(rendered: Path) -> Path:
    return rendered.with_suffix(".jpg")


def _finish_video(item: Source, done_dir: Path, rendered: Path | None = None) -> None:
    """Move the processed source into done/, whether it is a single video or an entire flight folder."""
    source, folder = item.video, item.folder
    try:
        done_dir.mkdir(parents=True, exist_ok=True)
        if folder is not None and item.logs:
            shutil.move(folder, _free_destination(done_dir, folder.name))
        elif folder is not None:
            target = done_dir / folder.name
            target.mkdir(parents=True, exist_ok=True)
            shutil.move(source, _free_destination(target, source.name))
            # Finder leaves .DS_Store behind: hidden metadata alone must not keep an emptied folder in videos/.
            leftovers = list(folder.iterdir())
            if all(is_hidden(path) and path.is_file() for path in leftovers):
                for path in leftovers:
                    path.unlink()
                folder.rmdir()
        else:
            shutil.move(source, _free_destination(done_dir, source.name))
    except OSError as exc:
        raise FpvError(f"Cannot move {folder or source} to {done_dir}: {exc}") from exc

    if rendered is not None:
        for path in (rendered, _thumbnail_path(rendered)):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                raise FpvError(f"Cannot delete output file {path}: {exc}") from exc


def _prepare_overlay(ffmpeg: Path, ffprobe: Path, source: Source, duration: float, cfg: Config,
                     out: Callable[[str], None], progress: ProgressFactory | None):
    """Synchronize the blackbox logs, find idle footage to cut, and prepare panels and chapters."""
    # Defer importing NumPy, OpenCV, and Pillow until processing a flight folder
    from .chapters import build_chapters, format_chapters
    from .flightdata import load_cycles
    from .overlay import FPS, OverlayRenderer, frame_count
    from .sync import compute_flow, synchronize, video_frame_times
    from .trim import build_timeline

    out(f"  {len(source.logs)} blackbox log file(s)")
    cycles = load_cycles(source.logs, out=out)
    armed = sum(flight.duration for cycle in cycles for flight in cycle)
    out(f"    {sum(map(len, cycles))} flight(s), {armed:.0f} s armed")

    out("  Synchronizing video with blackbox logs")
    pts = video_frame_times(ffprobe, source.video)
    missing = round(duration * FPS) - len(pts)
    out(f"    {len(pts)} frame(s) present" + (f" ({missing} missing)" if missing > 0 else ""))
    flow = compute_flow(ffmpeg, source.video, pts, progress("Optical flow", "frames") if progress else None)
    flights, clock = synchronize(flow, cycles, out)

    timeline = None
    if cfg.trim_idle:
        plan = build_timeline(flights, clock, frame_count(duration), FPS)
        if plan is None:
            out("    Warning: no flight detected, keeping the whole video")
        elif plan.has_cuts:
            timeline = plan
            clock_at = lambda frames: format_clock(round(frames / FPS))  # noqa: E731
            ranges = ", ".join(f"{clock_at(a)}-{clock_at(b)}" for a, b in plan.cuts)
            out(f"    Trimmed {clock_at(plan.n_source - plan.n_output)} of {clock_at(plan.n_source)}: {ranges}")
        else:
            out("    No idle phase to trim")

    renderer = OverlayRenderer(flights, clock, duration, style=cfg.overlay_style, timeline=timeline)
    covered = renderer.covered_frames() / max(1, renderer.n_source)
    out(f"    Flight data covers {covered * 100:.0f}% of the video")
    chapters = build_chapters(
        flights, clock, duration, cfg.chapter_intro, lambda k: render_chapter_title(cfg, k), timeline=timeline,
    )
    if chapters:
        out(f"  {len(chapters)} chapter(s)")
    else:
        out("  No chapters (YouTube requires three or more, each at least 10 s long)")
    out("  Rendering 1920x1080 video with telemetry (H.264)")
    return renderer, format_chapters(chapters)


def _next_index(cfg: Config, taken: Iterable[int], playlist_titles: Iterable[str]) -> int:
    """Use the playlist as the shared source of truth for flight numbers across computers.

    Local records count because videos with pending playlist additions are absent from the playlist.
    ``taken`` also holds numbers assigned earlier in this run, including dry runs that write no records.
    """
    playlist_numbers = (
        number for title in playlist_titles if (number := parse_title_number(cfg, title)) is not None
    )
    return max([cfg.start_index - 1, *taken, *playlist_numbers]) + 1


def run(
    cfg: Config,
    *,
    dry_run: bool,
    unlisted: bool,
    state_path: Path | None,
    client_factory: Callable[[Config], youtube.YouTubeClient] | None = None,
    rng: random.Random | None = None,
    out: Callable[[str], None] = print,
    progress: ProgressFactory | None = None,
) -> int:
    ffmpeg, ffprobe = resolve_binaries(cfg)
    warnings: list[str] = []
    try:
        tracks = validate_tracks(cfg, load_tracks(cfg), warnings=warnings)
    finally:
        for warning in warnings:
            out(f"Warning: {warning}")
    state_path = cfg.state_file if state_path is None else Path.cwd() / state_path
    state = load_state(state_path)
    taken = [record.index for record in state.videos.values()]

    client = None
    playlist_id = cfg.playlist_id or ""
    if not dry_run:
        if not playlist_id.strip():
            raise FpvError("Run `fpv-uploader playlists` and set playlist_id in config.yaml.")
        factory = youtube.connect if client_factory is None else client_factory
        client = factory(cfg)
    else:
        out("Render only: flight numbers are provisional and use only local state and start_index.")

    videos, notes = discover(cfg)
    for note in notes:
        out(f"Note: {note}")
    if not videos:
        out(f"No videos to process in {cfg.videos_dir}.")
        return 0

    rng = random.Random() if rng is None else rng
    privacy = "unlisted" if unlisted else "public"
    uploaded: list[VideoRecord] = []
    rendered_count = 0
    already_done: list[str] = []
    for number, item in enumerate(videos, start=1):
        source = item.video
        try:
            digest = file_sha256(source)
        except OSError as exc:
            raise FpvError(f"Cannot read video {source}: {exc}") from exc

        label = f"[{number}/{len(videos)}] {item.relative}"
        record = state.videos.get(digest)
        output_duration = None
        timeline = None
        if record is not None:
            rendered = cfg.output_dir / f"{output_name(record.source)}.mov"
            if record.thumbnail_set and record.playlist_item_id:
                out(f"{label} → already processed")
                if client is not None:
                    _finish_video(item, cfg.done_dir, rendered)
                already_done.append(item.relative)
                continue
            pending = "playlist addition" if record.thumbnail_set else "thumbnail"
            if client is None:
                out(f"{label} → {pending} pending")
                continue
            out(f"{label} → resuming {pending} for {record.title}")
            index = record.index
        else:
            duration = video_duration(ffprobe, source)
            timed_label = f"{label} ({format_clock(round(duration))})"
            overlay = None
            chapters = ""
            if item.logs:
                out(f"{timed_label}: flight folder")
                overlay, chapters = _prepare_overlay(ffmpeg, ffprobe, item, duration, cfg, out, progress)
                if overlay is not None:
                    timeline = overlay.timeline
            output_duration = timeline.duration if timeline is not None else duration
            selected, cursor = pick(
                cfg.audio_mode, tracks, output_duration, cfg.crossfade_seconds, rng, state.audio_cursor
            )
            rendered = render_video(
                ffmpeg, ffprobe, source, selected, cfg, overlay=overlay, name=item.output_name,
                progress=progress("Rendering", "frames") if progress and overlay is not None else None,
            )

            index = _next_index(cfg, taken, client.playlist_titles(playlist_id) if client is not None else [])
            taken.append(index)
            title = render_title(cfg, index)
            description = render_description(cfg, index, selected, chapters)
            out(f"{timed_label} → {title}")
            for track in selected:
                out(f"  - {track.title} — {track.artist}")

        thumbnail_path = _thumbnail_path(rendered)
        if record is None or not record.thumbnail_set:
            from . import thumbnail

            thumbnail.write(ffmpeg, ffprobe, source, index, cfg, thumbnail_path, duration=output_duration,
                            to_source=timeline.to_source if timeline is not None else None)

        if record is None:
            if client is None:
                out(description)
                out(f"Rendered video: {rendered}")
                out(f"Thumbnail: {thumbnail_path}")
                state.audio_cursor = cursor
                rendered_count += 1
                continue

            youtube_id = client.upload(rendered, title, description, privacy, cfg, progress=out)
            record = VideoRecord(
                source=item.relative,
                index=index,
                title=title,
                youtube_id=youtube_id,
                playlist_item_id=None,
                tracks=[track.file for track in selected],
                uploaded_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
            state.videos[digest] = record
            state.audio_cursor = cursor
            _save_state(state_path, state)
            uploaded.append(record)

        if not record.thumbnail_set:
            client.set_thumbnail(record.youtube_id, thumbnail_path)
            record.thumbnail_set = True
            _save_state(state_path, state)
        if not record.playlist_item_id:
            record.playlist_item_id = client.add_to_playlist_top(playlist_id, record.youtube_id)
            _save_state(state_path, state)
        _finish_video(item, cfg.done_dir, rendered)

    if dry_run:
        out(f"Rendered {rendered_count} video(s) to {cfg.output_dir}. Nothing was uploaded.")
        return 0
    out(f"{len(uploaded)} video(s) uploaded")
    for record in uploaded:
        out(f"  - {record.title} — https://youtu.be/{record.youtube_id}")
    out(f"{len(already_done)} video(s) already processed")
    for name in already_done:
        out(f"  - {name}")
    return 0
