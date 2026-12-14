"""Locate FFmpeg tools and read media metadata for rendering and frame selection."""

import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import Config
from .errors import FpvError


def is_hidden(path: Path) -> bool:
    # macOS metadata such as AppleDouble files and .DS_Store is not media.
    return path.name.startswith(".")


def natural_key(name: str) -> list[str | int]:
    return [int(part) if part.isdecimal() else part.casefold() for part in re.split(r"(\d+)", name)]


def _resolve_binary(name: str, configured_path: Path | None) -> Path:
    found = shutil.which(name)
    if found is not None:
        return Path(found)
    if configured_path is not None and configured_path.is_file():
        return configured_path
    install = "brew install ffmpeg" if sys.platform == "darwin" else "winget install --id Gyan.FFmpeg -e"
    raise FpvError(f"{name} not found. To install FFmpeg, run {install}")


def resolve_binaries(cfg: Config) -> tuple[Path, Path]:
    return _resolve_binary("ffmpeg", cfg.ffmpeg_path), resolve_ffprobe(cfg)


def resolve_ffprobe(cfg: Config) -> Path:
    return _resolve_binary("ffprobe", cfg.ffprobe_path)


def probe(ffprobe: Path, path: Path, *, show_entries: str | None = None) -> dict[str, Any]:
    entries = ["-show_format", "-show_streams"] if show_entries is None else ["-show_entries", show_entries]
    return _probe_json(ffprobe, path, entries)


def count_video_packets(ffprobe: Path, path: Path) -> int:
    info = _probe_json(
        ffprobe, path, ["-select_streams", "v:0", "-count_packets", "-show_entries", "stream=nb_read_packets"]
    )
    try:
        return int(info["streams"][0]["nb_read_packets"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise FpvError(f"ffprobe did not report a video packet count for {path}.") from exc


def run_ffprobe(ffprobe: Path, path: Path, options: list[str], output_format: str) -> str:
    command = [ffprobe, "-v", "error", *options, "-of", output_format, path]
    try:
        result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", check=True)
    except subprocess.CalledProcessError as exc:
        raise FpvError(f"ffprobe failed for {path} (exit code {exc.returncode}): {exc.stderr.strip()}") from exc
    except OSError as exc:
        raise FpvError(f"Cannot run ffprobe ({ffprobe}): {exc}") from exc
    return result.stdout


def _probe_json(ffprobe: Path, path: Path, options: list[str]) -> dict[str, Any]:
    stdout = run_ffprobe(ffprobe, path, options, "json")
    try:
        info = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise FpvError(f"Invalid ffprobe JSON response for {path}: {exc}") from exc
    if not isinstance(info, dict):
        raise FpvError(f"Expected a JSON object in the ffprobe response for {path}.")
    return info


def media_duration(info: dict[str, Any]) -> float:
    return float(info["format"]["duration"])


def video_duration(ffprobe: Path, source: Path) -> float:
    info = probe(ffprobe, source, show_entries="format=duration")
    try:
        duration = media_duration(info)
    except (KeyError, TypeError, ValueError) as exc:
        raise FpvError(f"Source duration is unavailable for {source}.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise FpvError(f"Invalid source duration for {source}.")
    return duration
