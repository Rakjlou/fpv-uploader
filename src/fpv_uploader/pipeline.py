"""Render flights for reuse and save each YouTube step before moving the original media."""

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
from .render import render_path, render_video
from .render_sidecar import RenderSidecar, read_sidecar, reusable_render, save_sidecar, sidecar_path
from .soundtrack import pick
from .sources import Source, discover, output_name
from .state import State, VideoRecord, file_sha256, load_state, save_state
from .tracks import Track, load_tracks, validate_tracks

ProgressFactory = Callable[[str, str], ProgressFn]


def _state_path(cfg: Config, override: Path | None) -> Path:
    return cfg.state_file if override is None else Path.cwd() / override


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
        for path in (sidecar_path(rendered), rendered, _thumbnail_path(rendered)):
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
    """
    playlist_numbers = (
        number for title in playlist_titles if (number := parse_title_number(cfg, title)) is not None
    )
    return max([cfg.start_index - 1, *taken, *playlist_numbers]) + 1


def _source_digest(item: Source) -> str:
    try:
        return file_sha256(item.video)
    except OSError as exc:
        raise FpvError(f"Cannot read video {item.video}: {exc}") from exc


def _render_tracks(cfg: Config, out: Callable[[str], None]) -> list[Track]:
    warnings: list[str] = []
    try:
        return validate_tracks(cfg, load_tracks(cfg), warnings=warnings)
    finally:
        for warning in warnings:
            out(f"Warning: {warning}")


def _sources(cfg: Config, out: Callable[[str], None]) -> list[Source]:
    sources, notes = discover(cfg)
    for note in notes:
        out(f"Note: {note}")
    if not sources:
        out(f"No videos to process in {cfg.videos_dir}.")
    return sources


def next_audio_cursor(cfg: Config, state: State, sources: Iterable[Source]) -> int:
    # Read sidecars without hashing the source videos. A stale cursor may harmlessly skip a few tracks.
    cursor = state.audio_cursor
    for item in sources:
        sidecar = read_sidecar(render_path(cfg, item.output_name))
        if sidecar is not None:
            cursor = max(cursor, sidecar.audio_cursor)
    return cursor


def _flight_text(cfg: Config, index: int, sidecar: RenderSidecar) -> tuple[str, str]:
    return render_title(cfg, index), render_description(cfg, index, sidecar.tracks, sidecar.chapters)


def _report_flight(label: str, title: str, sidecar: RenderSidecar, out: Callable[[str], None]) -> None:
    timeline = sidecar.timeline
    source_duration = timeline.n_source / timeline.fps if timeline is not None else sidecar.output_duration
    out(f"{label} ({format_clock(round(source_duration))}) → {title}")
    for track in sidecar.tracks:
        out(f"  - {track.title} — {track.artist}")


def _write_thumbnail(
    cfg: Config, item: Source, rendered: Path, index: int, sidecar: RenderSidecar | None,
    binaries: tuple[Path, Path],
) -> None:
    from . import thumbnail

    timeline = sidecar.timeline if sidecar is not None else None
    thumbnail.write(*binaries, item.video, index, cfg, _thumbnail_path(rendered),
                    duration=sidecar.output_duration if sidecar is not None else None,
                    to_source=timeline.to_source if timeline is not None else None)


def render_source(
    cfg: Config, item: Source, digest: str, *,
    binaries: tuple[Path, Path], tracks: list[Track], rng: random.Random, audio_cursor: int,
    label: str | None = None, out: Callable[[str], None] = print, progress: ProgressFactory | None = None,
) -> RenderSidecar:
    """Render one source and save the metadata needed to publish it."""
    path = sidecar_path(render_path(cfg, item.output_name))
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise FpvError(f"Cannot delete render sidecar {path}: {exc}") from exc

    label = item.relative if label is None else label
    ffmpeg, ffprobe = binaries
    duration = video_duration(ffprobe, item.video)
    overlay = None
    chapters = ""
    if item.logs:
        out(f"{label} ({format_clock(round(duration))}): flight folder")
        overlay, chapters = _prepare_overlay(ffmpeg, ffprobe, item, duration, cfg, out, progress)
    timeline = overlay.timeline if overlay is not None else None
    output_duration = timeline.duration if timeline is not None else duration
    selected, cursor = pick(cfg.audio_mode, tracks, output_duration, cfg.crossfade_seconds, rng, audio_cursor)
    rendered = render_video(
        ffmpeg, ffprobe, item.video, selected, cfg, overlay=overlay, name=item.output_name,
        progress=progress("Rendering", "frames") if progress and overlay is not None else None,
    )
    try:
        return save_sidecar(rendered, cfg, digest, tracks=selected, audio_cursor=cursor, chapters=chapters,
                            output_duration=output_duration, timeline=timeline)
    except OSError as exc:
        raise FpvError(f"Cannot save render sidecar for {rendered}: {exc}") from exc


def _playlist_id(cfg: Config) -> str:
    if not cfg.playlist_id or not cfg.playlist_id.strip():
        raise FpvError("Run `fpv-uploader playlists` and set playlist_id in config.yaml.")
    return cfg.playlist_id


def publish_source(
    cfg: Config, item: Source, digest: str, *,
    state: State, state_path: Path, client: youtube.YouTubeClient, unlisted: bool,
    sidecar: RenderSidecar | None = None, label: str | None = None, out: Callable[[str], None] = print,
) -> VideoRecord:
    """Publish the supplied render or finish a previous upload."""
    label = item.relative if label is None else label
    record = state.videos.get(digest)
    if record is not None:
        rendered = render_path(cfg, output_name(record.source))
        pending = record.pending
        status = "already processed" if pending is None else f"resuming {pending} for {record.title}"
        out(f"{label} → {status}")
        if pending == "thumbnail":
            _write_thumbnail(cfg, item, rendered, record.index, read_sidecar(rendered, digest), resolve_binaries(cfg))
    else:
        if sidecar is None:
            raise FpvError(f"No rendered video supplied for {item.relative}.")
        rendered = render_path(cfg, item.output_name)
        binaries = resolve_binaries(cfg)
        playlist_titles = client.playlist_titles(_playlist_id(cfg))
        index = _next_index(cfg, (entry.index for entry in state.videos.values()), playlist_titles)
        title, description = _flight_text(cfg, index, sidecar)
        _report_flight(label, title, sidecar, out)
        _write_thumbnail(cfg, item, rendered, index, sidecar, binaries)
        privacy = "unlisted" if unlisted else "public"
        youtube_id = client.upload(rendered, title, description, privacy, cfg, progress=out)
        record = VideoRecord(
            source=item.relative,
            index=index,
            title=title,
            youtube_id=youtube_id,
            playlist_item_id=None,
            tracks=[track.file for track in sidecar.tracks],
            uploaded_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        state.videos[digest] = record
        # Renders can be published in any order. Never move back to tracks that were already used.
        state.audio_cursor = max(state.audio_cursor, sidecar.audio_cursor)
        _save_state(state_path, state)

    if record.pending == "thumbnail":
        client.set_thumbnail(record.youtube_id, _thumbnail_path(rendered))
        record.thumbnail_set = True
        _save_state(state_path, state)
    if record.pending == "playlist addition":
        record.playlist_item_id = client.add_to_playlist_top(_playlist_id(cfg), record.youtube_id)
        _save_state(state_path, state)
    _finish_video(item, cfg.done_dir, rendered)
    return record


def render(
    cfg: Config, *, state_path: Path | None = None, force: bool = False, rng: random.Random | None = None,
    out: Callable[[str], None] = print, progress: ProgressFactory | None = None,
) -> int:
    binaries = resolve_binaries(cfg)
    tracks = _render_tracks(cfg, out)
    state = load_state(_state_path(cfg, state_path))
    out("Render only: flight numbers are provisional and use only local state and start_index.")
    sources = _sources(cfg, out)
    if not sources:
        return 0

    rng = random.Random() if rng is None else rng
    index = _next_index(cfg, (entry.index for entry in state.videos.values()), [])
    rendered_count = 0
    for number, item in enumerate(sources, start=1):
        digest = _source_digest(item)
        label = f"[{number}/{len(sources)}] {item.relative}"
        record = state.videos.get(digest)
        if record is not None:
            pending = record.pending
            status = "already processed" if pending is None else f"{pending} pending"
            out(f"{label} → {status}")
            continue
        rendered = render_path(cfg, item.output_name)
        sidecar = None if force else reusable_render(rendered, digest)
        if sidecar is not None and sidecar.matches_settings(cfg):
            out(f"{label} → already rendered")
        else:
            sidecar = render_source(cfg, item, digest, binaries=binaries, tracks=tracks, rng=rng,
                                    audio_cursor=next_audio_cursor(cfg, state, sources),
                                    label=label, out=out, progress=progress)
            title, description = _flight_text(cfg, index, sidecar)
            _report_flight(label, title, sidecar, out)
            _write_thumbnail(cfg, item, rendered, index, sidecar, binaries)
            out(description)
            out(f"Rendered video: {rendered}")
            out(f"Thumbnail: {_thumbnail_path(rendered)}")
            rendered_count += 1
        index += 1
    out(f"Rendered {rendered_count} video(s) to {cfg.output_dir}. Nothing was uploaded.")
    return 0


def _publish_sources(
    cfg: Config, *, render_missing: bool, unlisted: bool, state_path: Path | None,
    client_factory: Callable[[Config], youtube.YouTubeClient] | None,
    rng: random.Random | None, out: Callable[[str], None], progress: ProgressFactory | None,
) -> int:
    state_path = _state_path(cfg, state_path)
    state = load_state(state_path)
    factory = youtube.connect if client_factory is None else client_factory

    def connect() -> youtube.YouTubeClient:
        _playlist_id(cfg)
        return factory(cfg)

    client = connect() if render_missing else None
    sources = _sources(cfg, out)
    if not sources and render_missing:
        return 0

    rng = random.Random() if rng is None else rng
    tracks = None
    uploaded: list[VideoRecord] = []
    already_done: list[str] = []
    for number, item in enumerate(sources, start=1):
        digest = _source_digest(item)
        label = f"[{number}/{len(sources)}] {item.relative}"
        record = state.videos.get(digest)
        sidecar = None
        if record is None:
            sidecar = reusable_render(render_path(cfg, item.output_name), digest)
            if sidecar is None or not sidecar.matches_settings(cfg):
                if not render_missing:
                    status = "not rendered" if sidecar is None else "rendered with other settings, render it again"
                    out(f"{label} → {status}")
                    continue
                if tracks is None:
                    tracks = _render_tracks(cfg, out)
                sidecar = render_source(cfg, item, digest, binaries=resolve_binaries(cfg), tracks=tracks,
                                        rng=rng, audio_cursor=next_audio_cursor(cfg, state, sources),
                                        label=label, out=out, progress=progress)
        elif record.pending is None:
            already_done.append(item.relative)
        if client is None:
            client = connect()
        published = publish_source(cfg, item, digest, state=state, state_path=state_path, client=client,
                                   unlisted=unlisted, sidecar=sidecar, label=label, out=out)
        if record is None:
            uploaded.append(published)

    if client is None:
        out("Nothing is ready to publish. Run `fpv-uploader render` first.")
        return 0
    out(f"{len(uploaded)} video(s) uploaded")
    for record in uploaded:
        out(f"  - {record.title} — https://youtu.be/{record.youtube_id}")
    out(f"{len(already_done)} video(s) already processed")
    for name in already_done:
        out(f"  - {name}")
    return 0


def publish(
    cfg: Config, *, unlisted: bool = False, state_path: Path | None = None,
    client_factory: Callable[[Config], youtube.YouTubeClient] | None = None, out: Callable[[str], None] = print,
) -> int:
    return _publish_sources(cfg, render_missing=False, unlisted=unlisted, state_path=state_path,
                            client_factory=client_factory, rng=None, out=out, progress=None)


def run(
    cfg: Config, *, unlisted: bool = False, state_path: Path | None = None,
    client_factory: Callable[[Config], youtube.YouTubeClient] | None = None,
    rng: random.Random | None = None, out: Callable[[str], None] = print, progress: ProgressFactory | None = None,
) -> int:
    return _publish_sources(cfg, render_missing=True, unlisted=unlisted, state_path=state_path,
                            client_factory=client_factory, rng=rng, out=out, progress=progress)
