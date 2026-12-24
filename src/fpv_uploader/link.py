"""List DVR videos and blackbox armings, then split a complete dump by video.

Validate the mapping before changing files. Write the raw log slices first,
rename the videos into place, and archive the complete dump last.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from shutil import rmtree

from .blackbox import BlackboxError, read_logs
from .config import Config
from .errors import FpvError
from .flightdata import group_cycles, to_flight
from .media import is_hidden, resolve_ffprobe, video_duration
from .sources import BLACKBOX_NAME, flight_files, require_new, video_extensions


@dataclass(frozen=True)
class VideoInfo:
    path: Path
    duration: float


@dataclass(frozen=True)
class LogInfo:
    number: int
    power_cycle: int
    duration: float
    max_throttle: float | None  # Stick position from 0 to 1.


@dataclass(frozen=True)
class LinkResult:
    folders: list[Path]
    archive: Path
    unlinked: list[int]



def _folder_files(cfg: Config, folder: str | Path) -> tuple[list[Path], Path]:
    path = Path(folder)
    if path == Path(path.name) and (cfg.videos_dir / path).is_dir():
        path = cfg.videos_dir / path
    path = path.resolve()
    videos, logs, _ = flight_files(path, video_extensions(cfg))
    if not videos:
        raise FpvError(f"{path} contains no videos.")
    if len(logs) != 1:
        raise FpvError(f"{path} must contain exactly one blackbox log file. Found {len(logs)}.")
    return videos, logs[0]


def _read_dump(dump: Path) -> tuple[list[LogInfo], list[bytes]]:
    flights = []
    chunks = []
    devices = set()
    try:
        for raw, log in read_logs(dump):
            if len(log.main):
                flights.append(to_flight(log))
                chunks.append(raw)
                devices.add(log.headers.get("DeviceUID"))
    except BlackboxError as exc:
        raise FpvError(f"{dump.name}: {exc}") from exc
    if not flights:
        raise FpvError(f"{dump.name} contains no usable blackbox logs.")
    if len(devices) > 1:
        raise FpvError("The blackbox logs come from multiple drones.")

    logs = []
    for cycle, flights_in_cycle in enumerate(group_cycles(flights, allow_reset=all(devices)), 1):
        for flight in flights_in_cycle:
            throttle = float(flight.sticks[:, 1].max()) if flight.sticks is not None else None
            logs.append(LogInfo(len(logs) + 1, cycle, flight.duration, throttle))
    return logs, chunks


def inspect_folder(cfg: Config, folder: str | Path) -> tuple[list[VideoInfo], list[LogInfo]]:
    """Return media durations and numbered logs in video and flash order."""
    videos, dump = _folder_files(cfg, folder)
    logs, _ = _read_dump(dump)
    ffprobe = resolve_ffprobe(cfg)
    return [VideoInfo(video, video_duration(ffprobe, video)) for video in videos], logs


def _assign_logs(
    videos: list[Path], mapping: Iterable[tuple[str, Iterable[int]]], log_count: int,
) -> dict[Path, set[int]]:
    assignments: dict[Path, set[int]] = {}
    for name, numbers in mapping:
        key = name.casefold()
        matches = [video for video in videos if video.name.casefold() == key]
        if not matches:
            matches = [video for video in videos if video.stem.casefold() == key]
        if not matches:
            raise FpvError(f"Unknown video {name!r}.")
        if len(matches) > 1:
            raise FpvError(f"Ambiguous video {name!r}. Use a unique full file name.")
        video = matches[0]
        if video in assignments:
            raise FpvError(f"Video {video.name} was mentioned more than once.")
        selected = set()
        for number in numbers:
            if not 1 <= number <= log_count:
                raise FpvError(f"Log number {number!r} is out of range (1-{log_count}).")
            selected.add(number)
        assignments[video] = selected
    missing = [video.name for video in videos if video not in assignments]
    if missing:
        raise FpvError("Missing video assignments (use =none for a video without logs): " + ", ".join(missing))
    return assignments


def _remove_empty_input(folder: Path) -> None:
    entries = list(folder.iterdir())
    if all(is_hidden(entry) for entry in entries):
        for entry in entries:
            if entry.is_dir() and not entry.is_symlink():
                rmtree(entry)
            else:
                entry.unlink()
        folder.rmdir()


def apply_links(cfg: Config, folder: str | Path, mapping: Iterable[tuple[str, Iterable[int]]]) -> LinkResult:
    """Apply video names or stems paired with 1-based log numbers. An empty list means no logs."""
    videos, dump = _folder_files(cfg, folder)
    logs, chunks = _read_dump(dump)
    assignments = _assign_logs(videos, mapping, len(logs))
    original = dump.parent
    folders = [cfg.videos_dir / f"{original.name}_{index}" for index in range(1, len(videos) + 1)]
    archive = cfg.done_dir / original.name
    for target in [*folders, archive]:
        require_new(target)
    if archive in folders:
        raise FpvError(f"The archive and a video use the same target: {archive}")
    unlinked = sorted(set(range(1, len(logs) + 1)).difference(*assignments.values()))

    created = []
    moves = []
    try:
        cfg.videos_dir.mkdir(parents=True, exist_ok=True)
        for video, target in zip(videos, folders, strict=True):
            target.mkdir()
            created.append(target)
            if assignments[video]:
                with (target / BLACKBOX_NAME).open("xb") as output:
                    for number in sorted(assignments[video]):
                        output.write(chunks[number - 1])

        # Prepare the archive directory before moving media, so target conflicts fail early.
        archive.mkdir(parents=True)
        created.append(archive)
        destinations = [(video, target / video.name) for video, target in zip(videos, folders, strict=True)]
        for source, destination in [*destinations, (dump, archive / dump.name)]:
            require_new(destination)
            moves.append((source, destination))
            source.rename(destination)
        _remove_empty_input(original)
    except BaseException as exc:
        rollback_errors = []
        for source, destination in reversed(moves):
            if not destination.exists(follow_symlinks=False):
                continue
            try:
                original.mkdir(exist_ok=True)
                require_new(source)
                destination.rename(source)
            except (FpvError, OSError) as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        # Preserve any media still in a new folder if a rename back failed.
        if not rollback_errors:
            for target in reversed(created):
                try:
                    (target / BLACKBOX_NAME).unlink(missing_ok=True)
                    target.rmdir()
                except OSError as rollback_exc:
                    rollback_errors.append(str(rollback_exc))
        if rollback_errors:
            raise FpvError(f"{exc}\nCould not fully undo the link: {'; '.join(rollback_errors)}") from exc
        if isinstance(exc, OSError):
            raise FpvError(f"Cannot link {original}: {exc}") from exc
        raise
    return LinkResult(folders, archive, unlinked)
