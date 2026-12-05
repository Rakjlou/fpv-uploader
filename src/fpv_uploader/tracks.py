import math
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

import yaml

from .config import Config
from .errors import FpvError
from .media import media_duration, probe


AUDIO_EXTENSIONS = {".mp3", ".m4a", ".wav", ".flac", ".ogg"}
_LICENSE = "youtube-audio-library"


class TracksError(FpvError):
    """Erreur du catalogue des morceaux."""


@dataclass
class Track:
    file: str
    title: str
    artist: str
    duration: float
    license: str

    def path(self, cfg: Config) -> Path:
        return cfg.tracks_dir / self.file


def _read_catalog(path: Path) -> list[dict[str, Any]]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise TracksError(f"Impossible de lire le catalogue {path} : {exc}") from exc

    entries = data.get("tracks") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise TracksError(f"Le catalogue {path} doit contenir une liste de morceaux sous la clé tracks.")
    return entries


def _text(entry: dict[str, Any], key: str) -> str:
    value = entry.get(key)
    return value if isinstance(value, str) else ""


def load_tracks(cfg: Config) -> list[Track]:
    try:
        entries = _read_catalog(cfg.tracks_file)
    except FileNotFoundError as exc:
        raise TracksError(
            f"Catalogue absent ({cfg.tracks_file}). Lancez `fpv-uploader tracks sync`."
        ) from exc

    tracks = []
    for entry in entries:
        duration = entry.get("duration")
        tracks.append(
            Track(
                file=_text(entry, "file"),
                title=_text(entry, "title"),
                artist=_text(entry, "artist"),
                duration=float(duration) if type(duration) in (int, float) else 0.0,
                license=_text(entry, "license"),
            )
        )
    return tracks


def _audio_files(directory: Path) -> list[Path]:
    try:
        return sorted(
            (path for path in directory.iterdir() if path.suffix.lower() in AUDIO_EXTENSIONS and path.is_file()),
            key=lambda path: path.name,
        )
    except OSError as exc:
        raise TracksError(f"Impossible de lire le dossier des morceaux {directory} : {exc}") from exc


def validate_tracks(
    cfg: Config, tracks: list[Track], *, warnings: list[str] | None = None
) -> list[Track]:
    catalog_paths = {track.path(cfg) for track in tracks}
    missing = [path.name for path in _audio_files(cfg.tracks_dir) if path not in catalog_paths]
    errors = []
    if missing:
        errors.append(f"Fichiers sans entrée : {', '.join(missing)}. Lancez `fpv-uploader tracks sync`.")

    min_duration = 2 * cfg.crossfade_seconds
    usable = []
    for index, track in enumerate(tracks, start=1):
        label = track.file or f"Entrée {index}"
        problems = []
        if track.license != _LICENSE:
            problems.append(f"licence attendue {_LICENSE} (valeur : {track.license!r})")
        for key in ("file", "title", "artist"):
            if not getattr(track, key).strip():
                problems.append(f"champ {key} vide")
        if not 0 < track.duration < math.inf:
            problems.append("durée invalide (valeur finie supérieure à 0 attendue)")
        elif track.duration < min_duration:
            problems.append(f"durée trop courte pour le crossfade (minimum {min_duration:g} s)")
        if problems:
            errors.append(f"{label} : {', '.join(problems)}.")

        if track.file.strip() and not track.path(cfg).is_file():
            if warnings is not None:
                warnings.append(f"Entrée orpheline ignorée : {track.file}")
        elif not problems:
            usable.append(track)

    if not usable:
        errors.append("Aucun morceau utilisable.")
    if errors:
        raise TracksError("\n".join(errors))
    return usable


def _track_from_file(path: Path, ffprobe: Path) -> Track:
    info = probe(ffprobe, path, show_entries="format=duration:format_tags=title,artist")
    try:
        duration = media_duration(info)
    except (KeyError, TypeError, ValueError) as exc:
        raise TracksError(f"Durée ffprobe invalide pour {path.name}.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise TracksError(f"Durée ffprobe invalide pour {path.name}.")

    # Les MP3 de la Bibliothèque audio YouTube sont dépourvus de tags ID3.
    # Le nom « Titre - Artiste.mp3 » fournit ces valeurs en l'absence de tags.
    title, _, artist = path.stem.partition(" - ")
    tags = {key.lower(): value for key, value in info["format"].get("tags", {}).items()}
    return Track(
        file=path.name,
        title=_text(tags, "title").strip() or title.strip(),
        artist=_text(tags, "artist").strip() or artist.strip() or "Unknown",
        duration=round(duration, 2),
        license=_LICENSE,
    )


def _write_catalog(path: Path, entries: list[dict[str, Any]]) -> None:
    ordered_entries = []
    for entry in entries:
        ordered = {field.name: entry[field.name] for field in fields(Track) if field.name in entry}
        ordered.update(entry)
        ordered_entries.append(ordered)

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
        ) as output:
            temp_path = Path(output.name)
            yaml.safe_dump({"tracks": ordered_entries}, output, sort_keys=False, allow_unicode=True)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_path, path)
        temp_path = None
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise TracksError(f"Impossible d'écrire le catalogue {path} : {exc}") from exc
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def sync_tracks(cfg: Config, ffprobe: Path) -> list[Track]:
    try:
        entries = _read_catalog(cfg.tracks_file)
    except FileNotFoundError:
        entries = None

    catalog = entries if entries is not None else []
    known_paths = {cfg.tracks_dir / _text(entry, "file") for entry in catalog}
    added = [
        _track_from_file(path, ffprobe)
        for path in _audio_files(cfg.tracks_dir)
        if path not in known_paths
    ]
    if added or entries is None:
        catalog.extend(asdict(track) for track in added)
        catalog.sort(key=lambda entry: _text(entry, "file"))
        _write_catalog(cfg.tracks_file, catalog)
    return added
