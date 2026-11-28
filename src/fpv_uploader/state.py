import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import FpvError


@dataclass
class VideoRecord:
    source: str
    index: int
    title: str
    youtube_id: str
    playlist_item_id: str | None
    tracks: list[str]
    uploaded_at: str


@dataclass
class State:
    version: int = field(default=1, kw_only=True)
    next_index: int
    audio_cursor: int
    videos: dict[str, VideoRecord] = field(default_factory=dict)


def load_state(path: Path, start_index: int) -> tuple[State, bool]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return State(next_index=start_index, audio_cursor=0), False
    except (OSError, UnicodeError) as exc:
        raise FpvError(f"Impossible de lire le fichier d'état {path} : {exc}") from exc

    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise FpvError(f"JSON invalide dans le fichier d'état {path} : {exc}") from exc

    if not isinstance(data, dict):
        raise FpvError(f"Le fichier d'état {path} doit contenir un objet JSON.")
    version = data.get("version")
    if type(version) is not int or version != 1:
        raise FpvError(f"Version d'état inconnue dans {path} : {version!r}.")

    next_index = data.get("next_index")
    audio_cursor = data.get("audio_cursor")
    records = data.get("videos")
    if type(next_index) is not int or type(audio_cursor) is not int or not isinstance(records, dict):
        raise FpvError(f"Champs next_index, audio_cursor ou videos invalides dans le fichier d'état {path}.")

    videos: dict[str, VideoRecord] = {}
    for sha256, entry in records.items():
        message = f"Enregistrement vidéo {sha256!r} invalide dans le fichier d'état {path}."
        try:
            record = VideoRecord(**entry)
        except TypeError as exc:
            raise FpvError(message) from exc
        text_fields = (record.source, record.title, record.youtube_id, record.uploaded_at)
        if (
            type(record.index) is not int
            or not all(isinstance(value, str) for value in text_fields)
            or not isinstance(record.playlist_item_id, str | None)
            or not isinstance(record.tracks, list)
            or not all(isinstance(track, str) for track in record.tracks)
        ):
            raise FpvError(message)
        videos[sha256] = record

    return State(next_index=next_index, audio_cursor=audio_cursor, videos=videos), True


def save_state(path: Path, state: State) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
        ) as output:
            temp_path = Path(output.name)
            json.dump(asdict(state), output, indent=2, ensure_ascii=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
