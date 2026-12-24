"""Store the metadata needed to publish a verified render."""

import json
import math
import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .config import Config
from .state import write_json_atomic

if TYPE_CHECKING:
    from .tracks import Track
    from .trim import Timeline

_VERSION = 1
_SETTINGS = ("overlay_style", "trim_idle", "audio_mode", "crossfade_seconds", "fade_out_seconds",
             "audio_bitrate", "aspect")


@dataclass
class RenderTrack:
    file: str
    title: str
    artist: str


@dataclass
class RenderSidecar:
    version: int
    source_sha256: str
    tracks: list[RenderTrack]
    audio_cursor: int
    chapters: str
    output_duration: float
    timeline: "Timeline | None"
    size: int
    settings: dict[str, str | bool | float]

    def matches_settings(self, cfg: Config) -> bool:
        return self.settings == _settings(cfg)


def _settings(cfg: Config) -> dict[str, str | bool | float]:
    return {key: getattr(cfg, key) for key in _SETTINGS}


def sidecar_path(rendered: Path) -> Path:
    return rendered.with_suffix(".json")


def save_sidecar(
    rendered: Path, cfg: Config, digest: str, *, tracks: "list[Track]", audio_cursor: int,
    chapters: str, output_duration: float, timeline: "Timeline | None",
) -> RenderSidecar:
    sidecar = RenderSidecar(
        version=_VERSION, source_sha256=digest, audio_cursor=audio_cursor, chapters=chapters,
        tracks=[RenderTrack(track.file, track.title, track.artist) for track in tracks],
        output_duration=output_duration, timeline=timeline, size=rendered.stat().st_size, settings=_settings(cfg),
    )
    write_json_atomic(sidecar_path(rendered), asdict(sidecar))
    return sidecar


def _read_timeline(keep: list[list[int]], n_source: int, fps: int) -> "Timeline":
    from .trim import Timeline

    if type(n_source) is not int or type(fps) is not int or not keep or not 0 < n_source / fps < math.inf:
        raise ValueError("Invalid trim timeline")
    ranges = []
    end = 0
    for start, stop in keep:
        if type(start) is not int or type(stop) is not int or not end <= start < stop <= n_source:
            raise ValueError("Invalid trim range")
        ranges.append((start, stop))
        end = stop
    return Timeline(tuple(ranges), n_source, fps)


def read_sidecar(rendered: Path, digest: str | None = None) -> RenderSidecar | None:
    """Read metadata even if the MOV is missing. Require a source match when given a digest."""
    try:
        data = json.loads(sidecar_path(rendered).read_text(encoding="utf-8"))
        data["tracks"] = [RenderTrack(**entry) for entry in data["tracks"]]
        if data["timeline"] is not None:
            data["timeline"] = _read_timeline(**data["timeline"])
        sidecar = RenderSidecar(**data)
        if (
            type(sidecar.version) is not int or sidecar.version != _VERSION
            or not isinstance(sidecar.source_sha256, str)
            or (digest is not None and sidecar.source_sha256 != digest)
            or type(sidecar.audio_cursor) is not int
            or type(sidecar.size) is not int or sidecar.size <= 0
            or type(sidecar.output_duration) not in (int, float) or not 0 < sidecar.output_duration < math.inf
            or not isinstance(sidecar.chapters, str) or not sidecar.tracks
            or not all(value.strip() for track in sidecar.tracks for value in (track.file, track.title, track.artist))
            or sidecar.settings.keys() != set(_SETTINGS)
            or (sidecar.timeline is not None and sidecar.timeline.duration != sidecar.output_duration)
        ):
            return None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError, RecursionError):
        return None
    return sidecar


def reusable_render(rendered: Path, digest: str) -> RenderSidecar | None:
    """Return metadata when the digest and MOV size match."""
    sidecar = read_sidecar(rendered, digest)
    if sidecar is None:
        return None
    try:
        info = rendered.stat()
    except OSError:
        return None
    return sidecar if stat.S_ISREG(info.st_mode) and info.st_size == sidecar.size else None
