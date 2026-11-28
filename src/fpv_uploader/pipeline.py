import math
import random
import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from . import youtube
from .config import Config, render_description, render_title
from .errors import FpvError
from .media import media_duration, natural_key, probe, resolve_binaries
from .render import render_video
from .soundtrack import pick
from .state import State, VideoRecord, file_sha256, load_state, save_state
from .tracks import load_tracks, validate_tracks


def _list_videos(cfg: Config) -> list[Path]:
    extensions = {extension.casefold() for extension in cfg.video_extensions}
    try:
        return sorted(
            (
                path for path in cfg.videos_dir.iterdir()
                if path.suffix.casefold() in extensions and path.is_file()
            ),
            key=lambda path: natural_key(path.name),
        )
    except OSError as exc:
        raise FpvError(f"Impossible de lire le dossier des vidéos {cfg.videos_dir} : {exc}") from exc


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


def _finish_video(source: Path, done_dir: Path, rendered: Path | None = None) -> None:
    try:
        done_dir.mkdir(parents=True, exist_ok=True)
        destination = done_dir / source.name
        suffix = 1
        while destination.exists() or destination.is_symlink():
            destination = done_dir / f"{source.stem} ({suffix}){source.suffix}"
            suffix += 1
        shutil.move(source, destination)
    except OSError as exc:
        raise FpvError(f"Impossible de déplacer {source} dans {done_dir} : {exc}") from exc

    if rendered is not None:
        try:
            rendered.unlink(missing_ok=True)
        except OSError as exc:
            raise FpvError(f"Impossible de supprimer le montage {rendered} : {exc}") from exc


def run(
    cfg: Config,
    *,
    dry_run: bool,
    unlisted: bool,
    state_path: Path | None,
    client_factory: Callable[[Config], youtube.YouTubeClient] | None = None,
    rng: random.Random | None = None,
    out: Callable[[str], None] = print,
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

    videos = _list_videos(cfg)
    if not videos:
        out(f"Aucune vidéo à traiter dans {cfg.videos_dir}.")
        return 0

    rng = random.Random() if rng is None else rng
    privacy = "unlisted" if unlisted else "public"
    uploaded: list[VideoRecord] = []
    skipped: list[str] = []
    already_done: list[str] = []
    for number, source in enumerate(videos, start=1):
        try:
            digest = file_sha256(source)
        except OSError as exc:
            raise FpvError(f"Impossible de lire la vidéo {source} : {exc}") from exc

        label = f"[{number}/{len(videos)}] {source.name}"
        record = state.videos.get(digest)
        if record is not None:
            if record.playlist_item_id:
                out(f"{label} → déjà faite")
                if client is not None:
                    _finish_video(source, cfg.done_dir)
                already_done.append(source.name)
                continue
            if client is None:
                out(f"{label} → ajout à la playlist en attente")
                skipped.append(source.name)
                continue
            out(f"{label} → reprise de l'ajout à la playlist pour {record.title}")
            rendered = cfg.output_dir / f"{Path(record.source).stem}.mov"
        else:
            index = state.next_index
            title = render_title(cfg, index)
            duration = _video_duration(ffprobe, source)
            selected, cursor = pick(
                cfg.audio_mode, tracks, duration, cfg.crossfade_seconds, rng, state.audio_cursor
            )
            description = render_description(cfg, index, selected)
            rendered = render_video(ffmpeg, ffprobe, source, selected, cfg)

            minutes, seconds = divmod(round(duration), 60)
            out(f"{label} ({minutes}:{seconds:02d}) → {title}")
            for track in selected:
                out(f"  - {track.title} — {track.artist}")
            if client is None:
                out(description)
                out(f"Montage : {rendered}")
                state.next_index += 1
                state.audio_cursor = cursor
                skipped.append(source.name)
                continue

            youtube_id = client.upload(rendered, title, description, privacy, cfg, progress=out)
            record = VideoRecord(
                source=source.name,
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
        _finish_video(source, cfg.done_dir, rendered)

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
