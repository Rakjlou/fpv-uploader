"""Render flights for reuse and save each YouTube step before moving the original media."""

import random
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from . import youtube
from .config import Config, parse_title_number, render_chapter_title, render_description, render_title, validate_metadata
from .console import ConsoleObserver, JobObserver, format_clock
from .errors import FpvError
from .media import is_hidden, resolve_binaries, video_duration
from .render import render_path, render_video
from .render_sidecar import RenderSidecar, read_sidecar, reusable_render, save_sidecar, sidecar_path
from .soundtrack import pick
from .sources import Source, discover, output_name
from .state import State, VideoRecord, file_sha256, load_state, save_state
from .tracks import Track, load_tracks, validate_tracks


class SourceState(StrEnum):
    NOT_RENDERED = "not rendered"
    RENDERED = "rendered"
    UPLOAD_PENDING = "upload pending"
    ARCHIVE_PENDING = "archive pending"


@dataclass(frozen=True)
class SourceStatus:
    status: SourceState
    record: VideoRecord | None = None
    sidecar: RenderSidecar | None = None


def source_status(cfg: Config, state: State, item: Source, digest: str) -> SourceStatus:
    """Report the saved state of a source independently of the current render settings."""
    record = state.videos.get(digest)
    if record is not None:
        rendered = render_path(cfg, output_name(record.source))
        status = SourceState.ARCHIVE_PENDING if record.pending is None else SourceState.UPLOAD_PENDING
        return SourceStatus(status, record=record, sidecar=read_sidecar(rendered, digest))
    sidecar = reusable_render(render_path(cfg, item.output_name), digest)
    status = SourceState.NOT_RENDERED if sidecar is None else SourceState.RENDERED
    return SourceStatus(status, sidecar=sidecar)


@dataclass
class PublishPreview:
    index: int
    title: str
    description: str


class StalePublishPreview(FpvError):
    """The playlist or local state advanced after the preview was made."""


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


def thumbnail_path(rendered: Path) -> Path:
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
        for path in (sidecar_path(rendered), rendered, thumbnail_path(rendered)):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                raise FpvError(f"Cannot delete output file {path}: {exc}") from exc


def _prepare_overlay(ffmpeg: Path, ffprobe: Path, source: Source, duration: float, cfg: Config,
                     observer: JobObserver):
    """Synchronize the blackbox logs, find idle footage to cut, and prepare panels and chapters."""
    # Defer importing NumPy, OpenCV, and Pillow until processing a flight folder
    from .chapters import build_chapters, format_chapters
    from .flightdata import load_cycles
    from .overlay import FPS, OverlayRenderer, frame_count
    from .sync import compute_flow, synchronize, video_frame_times
    from .trim import build_timeline

    observer.check()
    observer.stage("DECODE LOGS")
    observer.message(f"  {len(source.logs)} blackbox log file(s)")
    cycles = load_cycles(source.logs, out=observer.message)
    armed = sum(flight.duration for cycle in cycles for flight in cycle)
    observer.message(f"    {sum(map(len, cycles))} flight(s), {armed:.0f} s armed")

    observer.check()
    observer.stage("OPTICAL FLOW")
    observer.message("  Synchronizing video with blackbox logs")
    pts = video_frame_times(ffprobe, source.video)
    missing = round(duration * FPS) - len(pts)
    observer.message(f"    {len(pts)} frame(s) present" + (f" ({missing} missing)" if missing > 0 else ""))
    flow = compute_flow(ffmpeg, source.video, pts, observer)
    observer.stage("SYNC LOCK")
    flights, clock = synchronize(flow, cycles, observer)

    timeline = None
    if cfg.trim_idle:
        observer.stage("TRIM")
        plan = build_timeline(flights, clock, frame_count(duration), FPS)
        if plan is None:
            observer.message("    Warning: no flight detected, keeping the whole video")
        elif plan.has_cuts:
            timeline = plan
            clock_at = lambda frames: format_clock(round(frames / FPS))  # noqa: E731
            ranges = ", ".join(f"{clock_at(a)}-{clock_at(b)}" for a, b in plan.cuts)
            observer.message(f"    Trimmed {clock_at(plan.n_source - plan.n_output)} of {clock_at(plan.n_source)}: {ranges}")
        else:
            observer.message("    No idle phase to trim")

    observer.stage("PANELS")
    renderer = OverlayRenderer(flights, clock, duration, style=cfg.overlay_style, timeline=timeline)
    covered = renderer.covered_frames() / max(1, renderer.n_source)
    observer.message(f"    Flight data covers {covered * 100:.0f}% of the video")
    chapters = build_chapters(
        flights, clock, duration, cfg.chapter_intro, lambda k: render_chapter_title(cfg, k), timeline=timeline,
    )
    observer.message(f"  {len(chapters)} chapter(s)" if chapters else
                     "  No chapters (YouTube requires three or more, each at least 10 s long)")
    return renderer, format_chapters(chapters)


def next_index(cfg: Config, state: State, playlist_titles: Iterable[str]) -> int:
    """Use the playlist as the shared source of truth for flight numbers across computers.

    Local records count because videos with pending playlist additions are absent from the playlist.
    """
    playlist_numbers = (
        number for title in playlist_titles if (number := parse_title_number(cfg, title)) is not None
    )
    taken = (record.index for record in state.videos.values())
    return max([cfg.start_index - 1, *taken, *playlist_numbers]) + 1


def _source_digest(item: Source) -> str:
    try:
        return file_sha256(item.video)
    except OSError as exc:
        raise FpvError(f"Cannot read video {item.video}: {exc}") from exc


def render_tracks(cfg: Config, out: Callable[[str], None]) -> list[Track]:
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


def preview_publish(
    cfg: Config, sidecar: RenderSidecar, playlist_titles: Iterable[str], state: State,
) -> PublishPreview:
    """Build the publish metadata using the supplied playlist titles and local state."""
    index = next_index(cfg, state, playlist_titles)
    return PublishPreview(index, *_flight_text(cfg, index, sidecar))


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
    thumbnail.write(*binaries, item.video, index, cfg, thumbnail_path(rendered),
                    duration=sidecar.output_duration if sidecar is not None else None,
                    to_source=timeline.to_source if timeline is not None else None)


def render_source(
    cfg: Config, item: Source, digest: str, *,
    binaries: tuple[Path, Path], tracks: list[Track], rng: random.Random, audio_cursor: int,
    thumbnail_index: int | None = None, label: str | None = None, observer: JobObserver = JobObserver(),
) -> RenderSidecar:
    """Save a verified render and, when numbered, its provisional thumbnail."""
    observer.check()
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
    if item.logs and cfg.overlay_style != "off":
        observer.message(f"{label} ({format_clock(round(duration))}): flight folder")
        overlay, chapters = _prepare_overlay(ffmpeg, ffprobe, item, duration, cfg, observer)
    timeline = overlay.timeline if overlay is not None else None
    output_duration = timeline.duration if timeline is not None else duration
    observer.stage("SOUNDTRACK")
    selected, cursor = pick(cfg.audio_mode, tracks, output_duration, cfg.crossfade_seconds, rng, audio_cursor)
    observer.stage("COPY" if overlay is None else "FRAMES")
    if overlay is not None:
        observer.message("  Rendering 1920x1080 video with telemetry (H.264)")
    rendered = render_video(
        ffmpeg, ffprobe, item.video, selected, cfg, overlay=overlay, name=item.output_name,
        observer=observer,
    )
    try:
        sidecar = save_sidecar(rendered, cfg, digest, tracks=selected, audio_cursor=cursor, chapters=chapters,
                               output_duration=output_duration, timeline=timeline)
    except OSError as exc:
        raise FpvError(f"Cannot save render sidecar for {rendered}: {exc}") from exc

    if thumbnail_index is not None:
        # Finish the JPEG once the verified MOV and sidecar are committed.
        observer.stage("THUMBNAIL")
        _write_thumbnail(cfg, item, rendered, thumbnail_index, sidecar, binaries)
    return sidecar


def preview_with_thumbnail(
    cfg: Config, item: Source, sidecar: RenderSidecar, playlist_titles: Iterable[str], state: State,
    *, thumbnail_index: int | None = None, edited: PublishPreview | None = None,
    label: str | None = None, observer: JobObserver = JobObserver(),
) -> PublishPreview:
    """Preview the metadata and number the thumbnail for the same flight."""
    if edited is None:
        preview = preview_publish(cfg, sidecar, playlist_titles, state)
    else:
        index = next_index(cfg, state, playlist_titles)
        if edited.index != index:
            raise StalePublishPreview(f"Flight number changed from {edited.index} to {index}. Preview the video again.")
        validate_metadata(edited.title, edited.description)
        preview = edited
    _report_flight(label or item.relative, preview.title, sidecar, observer.message)
    if preview.index != thumbnail_index:
        observer.check()
        observer.stage("PREPARE THUMBNAIL")
        _write_thumbnail(cfg, item, render_path(cfg, item.output_name), preview.index, sidecar, resolve_binaries(cfg))
    return preview


def _playlist_id(cfg: Config) -> str:
    if not cfg.playlist_id or not cfg.playlist_id.strip():
        raise FpvError("Run `fpv-uploader playlists` and set playlist_id in config.yaml.")
    return cfg.playlist_id


def publish_source(
    cfg: Config, item: Source, digest: str, *,
    state: State, state_path: Path, client: youtube.YouTubeClient, privacy: str,
    sidecar: RenderSidecar | None = None, label: str | None = None,
    preview: PublishPreview | None = None, observer: JobObserver = JobObserver(),
) -> VideoRecord:
    """Publish the supplied render or finish a previous upload."""
    observer.check()
    label = item.relative if label is None else label
    record = state.videos.get(digest)
    resuming = record is not None
    if resuming:
        rendered = render_path(cfg, output_name(record.source))
        pending = record.pending
        status = "already processed" if pending is None else f"resuming {pending} for {record.title}"
        observer.message(f"{label} → {status}")
    else:
        if sidecar is None:
            raise FpvError(f"No rendered video supplied for {item.relative}.")
        if privacy not in ("public", "unlisted", "private"):
            raise FpvError(f"Unknown YouTube privacy setting {privacy!r}.")
        rendered = render_path(cfg, item.output_name)
        preview = preview_with_thumbnail(cfg, item, sidecar, client.playlist_titles(_playlist_id(cfg)), state,
                                         edited=preview, label=label, observer=observer)
        observer.check()
        observer.stage("UPLOAD")
        completed = None

        def upload_progress(done: int, total: int) -> None:
            nonlocal completed
            # The final update comes after YouTube has accepted the video. Save its ID before
            # running another callback so cancellation cannot cause a second upload on resume.
            if done >= total:
                completed = (done, total)
            else:
                observer.check()
                observer.progress(done, total)

        youtube_id = client.upload(rendered, preview.title, preview.description, privacy, cfg,
                                   progress=upload_progress)
        record = VideoRecord(
            source=item.relative,
            index=preview.index,
            title=preview.title,
            youtube_id=youtube_id,
            playlist_item_id=None,
            tracks=[track.file for track in sidecar.tracks],
            uploaded_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        state.videos[digest] = record
        # Renders can be published in any order. Never move back to tracks that were already used.
        state.audio_cursor = max(state.audio_cursor, sidecar.audio_cursor)
        _save_state(state_path, state)
        if completed is not None:
            observer.progress(*completed)

    observer.check()
    if record.pending == "thumbnail":
        observer.stage("THUMBNAIL")
        if resuming:
            _write_thumbnail(cfg, item, rendered, record.index, read_sidecar(rendered, digest), resolve_binaries(cfg))
        client.set_thumbnail(record.youtube_id, thumbnail_path(rendered))
        record.thumbnail_set = True
        _save_state(state_path, state)
    observer.check()
    if record.pending == "playlist addition":
        observer.stage("PLAYLIST")
        record.playlist_item_id = client.add_to_playlist_top(_playlist_id(cfg), record.youtube_id)
        _save_state(state_path, state)
    observer.check()
    observer.stage("ARCHIVE")
    _finish_video(item, cfg.done_dir, rendered)
    return record


def render(
    cfg: Config, *, state_path: Path | None = None, force: bool = False, rng: random.Random | None = None,
    observer: JobObserver | None = None,
) -> int:
    observer = ConsoleObserver() if observer is None else observer
    out = observer.message
    binaries = resolve_binaries(cfg)
    tracks = render_tracks(cfg, out)
    state = load_state(_state_path(cfg, state_path))
    out("Render only: flight numbers are provisional and use only local state and start_index.")
    sources = _sources(cfg, out)
    if not sources:
        return 0

    rng = random.Random() if rng is None else rng
    index = next_index(cfg, state, [])
    rendered_count = 0
    for number, item in enumerate(sources, start=1):
        digest = _source_digest(item)
        label = f"[{number}/{len(sources)}] {item.relative}"
        current = source_status(cfg, state, item, digest)
        if current.record is not None:
            pending = current.record.pending
            status = "already processed" if pending is None else f"{pending} pending"
            out(f"{label} → {status}")
            continue
        rendered = render_path(cfg, item.output_name)
        sidecar = current.sidecar
        if not force and sidecar is not None and sidecar.matches_settings(cfg):
            out(f"{label} → already rendered")
        else:
            sidecar = render_source(cfg, item, digest, binaries=binaries, tracks=tracks, rng=rng,
                                    audio_cursor=next_audio_cursor(cfg, state, sources), thumbnail_index=index,
                                    label=label, observer=observer)
            title, description = _flight_text(cfg, index, sidecar)
            _report_flight(label, title, sidecar, out)
            out(description)
            out(f"Rendered video: {rendered}")
            out(f"Thumbnail: {thumbnail_path(rendered)}")
            rendered_count += 1
        index += 1
    out(f"Rendered {rendered_count} video(s) to {cfg.output_dir}. Nothing was uploaded.")
    return 0


def _publish_sources(
    cfg: Config, *, render_missing: bool, unlisted: bool, state_path: Path | None,
    client_factory: Callable[[Config], youtube.YouTubeClient] | None,
    rng: random.Random | None, observer: JobObserver | None,
) -> int:
    observer = ConsoleObserver() if observer is None else observer
    out = observer.message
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
        current = source_status(cfg, state, item, digest)
        sidecar = current.sidecar
        if current.record is None and (sidecar is None or not sidecar.matches_settings(cfg)):
            if not render_missing:
                status = "not rendered" if sidecar is None else "rendered with other settings, render it again"
                out(f"{label} → {status}")
                continue
            if tracks is None:
                tracks = render_tracks(cfg, out)
            sidecar = render_source(cfg, item, digest, binaries=resolve_binaries(cfg), tracks=tracks, rng=rng,
                                    audio_cursor=next_audio_cursor(cfg, state, sources), label=label, observer=observer)
        elif current.status == SourceState.ARCHIVE_PENDING:
            already_done.append(item.relative)
        if client is None:
            client = connect()
        published = publish_source(cfg, item, digest, state=state, state_path=state_path, client=client,
                                   privacy="unlisted" if unlisted else "public",
                                   sidecar=sidecar, label=label, observer=observer)
        if current.record is None:
            uploaded.append(published)

    if client is None:
        out("Nothing is ready to publish. Run `fpv-uploader render` first.")
        return 0
    out(f"{len(uploaded)} video(s) uploaded")
    for record in uploaded:
        out(f"  - {record.title} — {record.url}")
    out(f"{len(already_done)} video(s) already processed")
    for name in already_done:
        out(f"  - {name}")
    return 0


def publish(
    cfg: Config, *, unlisted: bool = False, state_path: Path | None = None,
    client_factory: Callable[[Config], youtube.YouTubeClient] | None = None,
    observer: JobObserver | None = None,
) -> int:
    return _publish_sources(cfg, render_missing=False, unlisted=unlisted, state_path=state_path,
                            client_factory=client_factory, rng=None, observer=observer)


def run(
    cfg: Config, *, unlisted: bool = False, state_path: Path | None = None,
    client_factory: Callable[[Config], youtube.YouTubeClient] | None = None,
    rng: random.Random | None = None, observer: JobObserver | None = None,
) -> int:
    return _publish_sources(cfg, render_missing=True, unlisted=unlisted, state_path=state_path,
                            client_factory=client_factory, rng=rng, observer=observer)
