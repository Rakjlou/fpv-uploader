"""Persist upload progress by source hash so an interrupted run can resume."""

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Callable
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
    thumbnail_set: bool = False

    @property
    def url(self) -> str:
        return f"https://youtu.be/{self.youtube_id}"

    @property
    def pending(self) -> str | None:
        if not self.thumbnail_set:
            return "thumbnail"
        return None if self.playlist_item_id else "playlist addition"


@dataclass
class State:
    version: int = field(default=1, kw_only=True)
    audio_cursor: int
    videos: dict[str, VideoRecord] = field(default_factory=dict)


def load_state(path: Path) -> State:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return State(audio_cursor=0)
    except (OSError, UnicodeError) as exc:
        raise FpvError(f"Cannot read state file {path}: {exc}") from exc

    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise FpvError(f"Invalid JSON in state file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise FpvError(f"State file {path} must contain a JSON object.")
    version = data.get("version")
    if type(version) is not int or version != 1:
        raise FpvError(f"Unknown state file version in {path}: {version!r}.")

    audio_cursor = data.get("audio_cursor")
    records = data.get("videos")
    if type(audio_cursor) is not int or not isinstance(records, dict):
        raise FpvError(f"Invalid audio_cursor or videos fields in state file {path}.")

    videos: dict[str, VideoRecord] = {}
    for sha256, entry in records.items():
        message = f"Invalid video record {sha256!r} in state file {path}."
        try:
            record = VideoRecord(**entry)
        except TypeError as exc:
            raise FpvError(message) from exc
        text_fields = (record.source, record.title, record.youtube_id, record.uploaded_at)
        if (
            type(record.index) is not int
            or type(record.thumbnail_set) is not bool
            or not all(isinstance(value, str) for value in text_fields)
            or not isinstance(record.playlist_item_id, str | None)
            or not isinstance(record.tracks, list)
            or not all(isinstance(track, str) for track in record.tracks)
        ):
            raise FpvError(message)
        videos[sha256] = record

    return State(audio_cursor=audio_cursor, videos=videos)


def save_state(path: Path, state: State) -> None:
    write_json_atomic(path, asdict(state))


def write_json_atomic(path: Path, data: dict[str, object]) -> None:
    write_text_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def write_text_atomic(path: Path, text: str, *, preserve_mode: bool = False) -> None:
    """Flush a temporary file beside the destination before replacing it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if preserve_mode else None
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            output.write(text.encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def file_sha256(path: Path, *, check_cancelled: Callable[[], None] = lambda: None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        check_cancelled()
        while chunk := source.read(1024 * 1024):
            check_cancelled()
            digest.update(chunk)
    return digest.hexdigest()
