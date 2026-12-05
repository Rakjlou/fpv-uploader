import math
import random
import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from . import youtube
from .chapters import build_chapters, format_chapters
from .config import Config, render_chapter_title, render_description, render_title
from .console import ProgressFn, format_clock
from .errors import FpvError
from .media import media_duration, probe, resolve_binaries
from .render import render_video
from .soundtrack import pick
from .sources import Source, discover, output_name
from .state import State, VideoRecord, file_sha256, load_state, save_state
from .tracks import load_tracks, validate_tracks

ProgressFactory = Callable[[str, str], ProgressFn]


def _video_duration(ffprobe: Path, source: Path) -> float:
    info = probe(ffprobe, source, show_entries="format=duration")
    try:
        duration = media_duration(info)
    except (KeyError, TypeError, ValueError) as exc:
        raise FpvError(f"Durée de la source indisponible pour {source}.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise FpvError(f"Durée de la source invalide pour {source}.")
    return duration


def _save_state(path: Path, state: State) -> None:
    try:
        save_state(path, state)
    except OSError as exc:
        raise FpvError(f"Impossible d'écrire le fichier d'état {path} : {exc}") from exc


def _free_destination(directory: Path, name: str) -> Path:
    destination = directory / name
    stem, suffix = Path(name).stem, Path(name).suffix
    number = 1
    while destination.exists() or destination.is_symlink():
        destination = directory / f"{stem} ({number}){suffix}"
        number += 1
    return destination


def _finish_video(item: Source, done_dir: Path, rendered: Path | None = None) -> None:
    """Range la source traitée dans done/ : la vidéo seule, ou tout le dossier de vol."""
    source, folder = item.video, item.folder
    try:
        done_dir.mkdir(parents=True, exist_ok=True)
        if folder is not None and item.logs:
            shutil.move(folder, _free_destination(done_dir, folder.name))
        elif folder is not None:
            target = done_dir / folder.name
            target.mkdir(parents=True, exist_ok=True)
            shutil.move(source, _free_destination(target, source.name))
            if not any(folder.iterdir()):
                folder.rmdir()
        else:
            shutil.move(source, _free_destination(done_dir, source.name))
    except OSError as exc:
        raise FpvError(f"Impossible de déplacer {folder or source} dans {done_dir} : {exc}") from exc

    if rendered is not None:
        try:
            rendered.unlink(missing_ok=True)
        except OSError as exc:
            raise FpvError(f"Impossible de supprimer le montage {rendered} : {exc}") from exc


def _prepare_overlay(ffmpeg: Path, ffprobe: Path, source: Source, duration: float, cfg: Config,
                     out: Callable[[str], None], progress: ProgressFactory | None):
    """Décode les journaux, synchronise la vidéo et prépare les panneaux et les chapitres."""
    # imports différés : numpy, OpenCV et Pillow ne sont chargés que pour les dossiers de vol
    from .flightdata import load_flights
    from .overlay import FPS, OverlayRenderer
    from .sync import compute_flow, find_clock, video_frame_times

    out(f"  Journaux blackbox ({len(source.logs)} fichier(s))")
    flights = load_flights(source.logs, out=out)
    armed = sum(flight.duration for flight in flights)
    out(f"    {len(flights)} vol(s), {armed:.0f} s armé au total")

    out("  Synchronisation vidéo / blackbox")
    pts = video_frame_times(ffprobe, source.video)
    missing = round(duration * FPS) - len(pts)
    out(f"    {len(pts)} images réelles dans la vidéo" + (f" ({missing} manquantes)" if missing > 0 else ""))
    flow = compute_flow(ffmpeg, source.video, pts, progress("Flux optique", "img") if progress else None)
    clock = find_clock(flow, flights, out=out)
    start_note = "après" if clock.offset > 0 else "avant"
    out(f"    → la vidéo a démarré {abs(clock.offset):.2f} s {start_note} le contrôleur de vol, "
        f"dérive d'horloge {clock.drift * 1e3:+.2f} ms/s")

    renderer = OverlayRenderer(flights, clock, duration, first_pts=float(pts[0]))
    covered = renderer.covered_frames() / max(1, renderer.n_frames)
    out(f"    données de vol affichées sur {covered * 100:.0f} % de la vidéo")
    chapters = build_chapters(flights, clock, duration, cfg.chapter_intro, lambda k: render_chapter_title(cfg, k))
    if chapters:
        out(f"  Chapitres : {len(chapters)}")
    else:
        out("  Chapitres : aucun (il en faut au moins 3 de 10 s)")
    out("  Rendu 1920x1080 avec télémétrie (H.264)")
    return renderer, format_chapters(chapters)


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
            out(f"Avertissement : {warning}")
    state_path = cfg.state_file if state_path is None else Path.cwd() / state_path
    state, _ = load_state(state_path, cfg.start_index)

    client = None
    playlist_id = cfg.playlist_id or ""
    if not dry_run:
        if not playlist_id.strip():
            raise FpvError("lancez `fpv-uploader playlists` et renseignez playlist_id dans config.yaml")
        factory = youtube.connect if client_factory is None else client_factory
        client = factory(cfg)

    videos, notes = discover(cfg)
    for note in notes:
        out(f"Note : {note}")
    if not videos:
        out(f"Aucune vidéo à traiter dans {cfg.videos_dir}.")
        return 0

    rng = random.Random() if rng is None else rng
    privacy = "unlisted" if unlisted else "public"
    uploaded: list[VideoRecord] = []
    skipped: list[str] = []
    already_done: list[str] = []
    for number, item in enumerate(videos, start=1):
        source = item.video
        try:
            digest = file_sha256(source)
        except OSError as exc:
            raise FpvError(f"Impossible de lire la vidéo {source} : {exc}") from exc

        label = f"[{number}/{len(videos)}] {item.relative}"
        record = state.videos.get(digest)
        if record is not None:
            if record.playlist_item_id:
                out(f"{label} → déjà faite")
                if client is not None:
                    _finish_video(item, cfg.done_dir)
                already_done.append(item.relative)
                continue
            if client is None:
                out(f"{label} → ajout à la playlist en attente")
                skipped.append(item.relative)
                continue
            out(f"{label} → reprise de l'ajout à la playlist pour {record.title}")
            rendered = cfg.output_dir / f"{output_name(record.source)}.mov"
        else:
            index = state.next_index
            title = render_title(cfg, index)
            duration = _video_duration(ffprobe, source)
            timed_label = f"{label} ({format_clock(round(duration))})"
            overlay = None
            chapters = ""
            if item.logs:
                out(f"{timed_label} : dossier de vol")
                overlay, chapters = _prepare_overlay(ffmpeg, ffprobe, item, duration, cfg, out, progress)
            selected, cursor = pick(
                cfg.audio_mode, tracks, duration, cfg.crossfade_seconds, rng, state.audio_cursor
            )
            description = render_description(cfg, index, selected, chapters)
            rendered = render_video(
                ffmpeg, ffprobe, source, selected, cfg, overlay=overlay, name=item.output_name,
                progress=progress("Rendu", "img") if progress and overlay is not None else None,
            )

            out(f"{timed_label} → {title}")
            for track in selected:
                out(f"  - {track.title} — {track.artist}")
            if client is None:
                out(description)
                out(f"Montage : {rendered}")
                state.next_index += 1
                state.audio_cursor = cursor
                skipped.append(item.relative)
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
            state.next_index += 1
            state.audio_cursor = cursor
            _save_state(state_path, state)
            uploaded.append(record)

        record.playlist_item_id = client.add_to_playlist_top(playlist_id, record.youtube_id)
        _save_state(state_path, state)
        _finish_video(item, cfg.done_dir, rendered)

    if dry_run:
        out(f"Dry-run : {len(skipped)} vidéo(s) montée(s) dans {cfg.output_dir}, rien n'a été uploadé.")
        return 0
    out(f"Vidéos uploadées ({len(uploaded)})")
    for record in uploaded:
        out(f"  - {record.title} — https://youtu.be/{record.youtube_id}")
    out(f"Vidéos ignorées ({len(skipped)})")
    for name in skipped:
        out(f"  - {name}")
    out(f"Vidéos déjà faites ({len(already_done)})")
    for name in already_done:
        out(f"  - {name}")
    return 0
