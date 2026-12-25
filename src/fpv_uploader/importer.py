"""Import DVR videos and optional blackbox logs into a new flight folder.

Each device has its own worker. Both workers stop before an incomplete folder is removed.
The originals can be erased only after all copies are verified.
"""
import hashlib
import os
import shutil
import signal
import string
import subprocess
import sys
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from pathlib import Path
from threading import Event, current_thread, main_thread

from .blackbox import BlackboxError, read_logs
from .config import Config
from .console import ProgressFn
from .errors import FpvError
from .media import is_hidden, natural_key
from .msp import CHUNK, FlashSummary, Msp, MspError, find_flight_controller
from .sources import BLACKBOX_NAME, require_new, video_extensions
from .state import file_sha256

COPY_CHUNK = 4 * 1024 * 1024
DRIVE_REMOVABLE = 2
MACOS_VOLUMES = Path("/Volumes")
POLL_SECONDS = 0.1  # A timed wait lets Windows deliver Ctrl+C to the main thread.
EJECT_TIMEOUT = 10  # Seconds to wait for macOS to unmount the card.


@dataclass(frozen=True)
class ImportResult:
    folder: Path
    needs_link: bool


class NoCardError(FpvError):
    """No DVR card is mounted."""


class ImportFailure(FpvError):
    """Report an import failure with the known result of deletion."""

    def __init__(self, message: str, *, erased: bool = False):
        self.erased = erased
        super().__init__(message if erased else f"{message} Nothing was erased.")


@dataclass(frozen=True)
class ClipDeleted:
    path: Path


@dataclass(frozen=True)
class FlashEmpty:
    pass


def import_event_message(event: ClipDeleted | FlashEmpty) -> str:
    if isinstance(event, ClipDeleted):
        return f"    Deleted {event.path.name} from the SD card"
    return "    Blackbox flash is empty"


def may_erase_flash(
    selected: Collection[Path], skipped: Iterable[Path], imported: Callable[[Path], bool],
) -> bool:
    """Every clip left on the card must already have a copy."""
    return bool(selected) and all(map(imported, skipped))


class Device(Enum):
    CARD = "Video"
    DRONE = "Blackbox"


class Phase(Enum):
    WAITING = auto()
    COPYING = auto()
    VERIFYING = auto()
    VERIFIED = auto()
    ERASING = auto()
    SAFE = auto()
    EJECT_REQUIRED = auto()


def probe_drone(port: str | None = None) -> tuple[str, FlashSummary]:
    """Read the identity and flash summary, then release the serial port."""
    msp, identity = find_flight_controller(port)
    with msp:
        return identity, msp.flash_summary()


def _removable_roots() -> list[Path]:
    """Find card candidates for the DVR layout DCIM/100DSCIM/PICTxxxx.AVI.

    macOS mounts every volume under /Volumes. The boot volume also appears there, as a symlink to /, and
    is_mount() is False for symlinks (os.path.ismount checks lstat first), so it skips the system disk.
    """
    if sys.platform == "darwin":
        try:
            return [entry for entry in MACOS_VOLUMES.iterdir() if entry.is_mount()]
        except OSError:
            return []
    if sys.platform != "win32":
        return []
    import ctypes

    roots = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        if ctypes.windll.kernel32.GetDriveTypeW(root) == DRIVE_REMOVABLE:
            roots.append(Path(root))
    return roots


def find_dvr_videos(cfg: Config, card: Path | None = None) -> tuple[Path, list[Path]]:
    """Find the DVR's SD card, a removable volume with a DCIM folder containing videos."""
    extensions = video_extensions(cfg)
    roots = [card] if card is not None else _removable_roots()
    found = []
    for root in roots:
        dcim = root / "DCIM"
        try:
            if not dcim.is_dir():
                continue
            videos = sorted((p for p in dcim.rglob("*")
                             if not is_hidden(p) and p.is_file() and p.suffix.casefold() in extensions),
                            key=lambda p: natural_key(str(p.relative_to(root))))
        except OSError:
            continue
        found.append((root, videos))
    if card is not None and not found:
        raise FpvError(f"No DCIM folder on {card}.")
    if not found:
        raise NoCardError("No DVR SD card detected (a removable volume with a DCIM folder).")
    if len(found) > 1:
        raise FpvError("Multiple SD cards detected: " + ", ".join(str(r) for r, _ in found) + ". Specify --sd.")
    return found[0]


def imported_video_index(cfg: Config) -> dict[int, set[str]]:
    """Index visible files by size so a batch of card videos needs only one directory scan."""
    by_size: dict[int, set[str]] = {}
    extensions = video_extensions(cfg)
    for root in dict.fromkeys((cfg.videos_dir, cfg.done_dir)):
        try:
            folders = [root]
            for folder in folders:
                try:
                    entries = list(folder.iterdir())
                except FileNotFoundError:
                    continue
                for entry in entries:
                    # A staged import or a symlink to the card is not a verified local copy.
                    if is_hidden(entry) or entry.is_symlink():
                        continue
                    if folder == root and entry.is_dir():
                        folders.append(entry)
                    elif entry.suffix.casefold() in extensions and entry.is_file():
                        by_size.setdefault(entry.stat().st_size, set()).add(entry.name.casefold())
        except OSError as exc:
            raise FpvError(f"Cannot check imported videos in {root}: {exc}") from exc
    return by_size


def already_imported(cfg: Config, video: Path, *, index: dict[int, set[str]] | None = None) -> bool:
    """Match a card video by size and name, allowing the importer's collision prefixes."""
    if index is None:
        index = imported_video_index(cfg)
    name = video.name.casefold()
    return any(saved == name or saved.endswith(f"_{name}") for saved in index.get(video.stat().st_size, ()))


def _destination_names(videos: list[Path]) -> list[str]:
    original = [video.name for video in videos]
    reserved = {BLACKBOX_NAME.casefold()}
    if len(reserved.union(name.casefold() for name in original)) == len(videos) + 1:
        return original
    names = []
    for video in videos:
        prefix = f"{video.parent.name}_{video.name}"
        name = prefix
        index = 2
        while name.casefold() in reserved:
            name = f"{index}_{prefix}"
            index += 1
        reserved.add(name.casefold())
        names.append(name)
    keys = list(map(natural_key, names))
    if all(left < right for left, right in zip(keys, keys[1:])):
        return names
    # Nested DCIM paths can put the same parent names in a different order.
    return [f"{index}_{name}" for index, name in enumerate(names, 1)]


def _copy_verified(
    source: Path, destination: Path, total: int, progress: ProgressFn,
    check_cancelled: Callable[[], None], verifying: Callable[[], None],
) -> None:
    """Compute the SHA-256 digest while copying, then read the copy back to compare digests."""
    digest = hashlib.sha256()
    done = 0
    try:
        check_cancelled()
        with source.open("rb") as src, destination.open("xb") as dst:
            while chunk := src.read(COPY_CHUNK):
                dst.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                progress(done, total)
                check_cancelled()
            dst.flush()
            os.fsync(dst.fileno())
        verifying()
        if done != total or file_sha256(destination, check_cancelled=check_cancelled) != digest.hexdigest():
            raise FpvError(f"The copy of {source} does not match the original.")
    except OSError as exc:
        raise FpvError(f"Cannot copy {source}: {exc}") from exc


def _download_logs(
    msp: Msp, used: int, destination: Path, out: Callable[[str], None], progress: ProgressFn,
    check_cancelled: Callable[[], None], report: Callable[[Device, Phase], None],
) -> None:
    def update(done: int, total: int) -> None:
        progress(done, total)
        check_cancelled()

    report(Device.DRONE, Phase.COPYING)
    out("Downloading blackbox logs over USB (about 90 KB/s)")
    check_cancelled()
    data = msp.download_flash(used, update)
    check_cancelled()
    report(Device.DRONE, Phase.VERIFYING)
    if len(data) != used or msp.flash_summary().used != used:
        raise FpvError("The blackbox flash changed during the download.")
    for offset in (0, max(0, used - CHUNK)):
        check_cancelled()
        expected = data[offset:offset + CHUNK]
        if msp.read_flash(offset, len(expected)) != expected:
            raise FpvError("The data read back from the blackbox flash differs from the download.")
    try:
        check_cancelled()
        with destination.open("xb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if file_sha256(destination, check_cancelled=check_cancelled) != hashlib.sha256(data).hexdigest():
            raise FpvError(f"The data written to {destination} does not match the download.")
    except OSError as exc:
        raise FpvError(f"Cannot save the blackbox dump to {destination}: {exc}") from exc
    try:
        logs = [log for _, log in read_logs(destination, check_cancelled=check_cancelled)]
    except BlackboxError as exc:
        raise FpvError(f"Cannot read the downloaded blackbox logs: {exc}") from exc
    corrupt = sum(log.corrupt_frames for log in logs)
    if corrupt:
        raise FpvError(f"{corrupt} corrupt blackbox frame(s).")
    logs = [log for log in logs if len(log.main)]
    if not logs:
        raise FpvError("The blackbox flash contains no usable logs. Use --no-blackbox to import only the videos.")
    duration = sum((log.main[-1, 1] - log.main[0, 1]) / 1e6 for log in logs)
    cut_tails = sum(log.cut_tail for log in logs)
    if cut_tails:
        out(f"    {cut_tails} log(s) cut by a power loss: last frame dropped")
    out(f"    {len(logs)} log(s), {duration:.0f} s of flight, decoding verified")
    check_cancelled()
    report(Device.DRONE, Phase.VERIFIED)


def _release_card(root: Path, out: Callable[[str], None]) -> bool:
    try:
        if sys.platform == "darwin" and root.is_mount():
            result = subprocess.run(
                ["diskutil", "eject", str(root)], capture_output=True, text=True, errors="replace", timeout=EJECT_TIMEOUT,
            )
            if result.returncode == 0:
                out("SD card: safe to remove")
                return True
            detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
            out(f"Warning: cannot eject the SD card: {detail}")
    except (OSError, subprocess.SubprocessError) as exc:
        out(f"Warning: cannot eject the SD card: {exc}")
    out("SD card: eject it before removing it")
    return False


def _fill_flight_folder(
    msp: Msp | None, used: int, copies: list[tuple[Path, Path, int]], folder: Path,
    out: Callable[[str], None], progress: Callable[[Device], ProgressFn], report: Callable[[Device, Phase], None],
    videos_verified: Callable[[], None], cancelled: Event, check_cancelled: Callable[[], None],
) -> None:
    def copy_videos() -> None:
        update = progress(Device.CARD)
        total = sum(size for _, _, size in copies)
        copied = 0

        def update_total(done: int, _: int) -> None:
            update(copied + done, total)

        for source, destination, size in copies:
            check_cancelled()
            report(Device.CARD, Phase.COPYING)
            out(f"Copying video {source.name} ({size / 1e6:.0f} MB)")
            _copy_verified(source, destination, size, update_total, check_cancelled,
                           lambda: report(Device.CARD, Phase.VERIFYING))
            copied += size
            out("    Copy verified (SHA-256)")
        check_cancelled()
        report(Device.CARD, Phase.VERIFIED)
        check_cancelled()
        videos_verified()

    with ThreadPoolExecutor(max_workers=2) as workers:
        try:
            pending = {workers.submit(copy_videos)}
            if used and msp is not None:
                pending.add(workers.submit(
                    _download_logs, msp, used, folder / BLACKBOX_NAME, out, progress(Device.DRONE), check_cancelled, report,
                ))
            while pending:
                done, pending = wait(pending, timeout=POLL_SECONDS, return_when=FIRST_EXCEPTION)
                for finished in done:
                    finished.result()
                check_cancelled()
        except BaseException:
            cancelled.set()
            raise


def file_stamp(path: Path) -> tuple[int, int, int, int]:
    """Identify a file's current content without reading it."""
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def run_import(
    cfg: Config,
    *,
    keep: bool = False,
    no_blackbox: bool = False,
    port: str | None = None,
    card: Path | None = None,
    videos: list[Path] | None = None,
    keep_flash: bool = False,
    single_flight: bool = False,
    out: Callable[[str], None] = print,
    progress: Callable[[Device], ProgressFn] = lambda _: lambda *_: None,
    status: Callable[[Device, Phase], None] = lambda *_: None,
    cancelled: Event | None = None,
    event: Callable[[ClipDeleted | FlashEmpty], None] | None = None,
) -> ImportResult:
    """Verify all copies before erasing. Honor the event and Ctrl+C until the first deletion starts."""
    report_event = event or (lambda notice: out(import_event_message(notice)))
    cancelled = cancelled if cancelled is not None else Event()
    interrupted = False

    def interrupt(*_) -> None:
        # Defer Ctrl+C so it cannot interrupt thread startup or joining.
        nonlocal interrupted
        interrupted = True

    def check_cancelled() -> None:
        if interrupted or cancelled.is_set():
            cancelled.set()
            raise ImportFailure("Import cancelled.")

    def release_card() -> None:
        status(Device.CARD, Phase.SAFE if _release_card(root, out) else Phase.EJECT_REQUIRED)

    handle_sigint = current_thread() is main_thread() and signal.getsignal(signal.SIGINT) is signal.default_int_handler
    msp = None
    erase_pending = erased = False
    try:
        check_cancelled()
        out("Looking for the SD card" if no_blackbox else "Looking for the drone and SD card")
        root, card_videos = find_dvr_videos(cfg, card)
        out(f"    SD card: {root} ({len(card_videos)} video(s))")
        check_cancelled()
        if not card_videos:
            raise FpvError("No video on the SD card.")
        wanted = {video.absolute() for video in (card_videos if videos is None else videos)}
        selected = [video for video in card_videos if video.absolute() in wanted]
        skipped = set(card_videos).difference(selected)
        if len(wanted) != len(selected):
            raise FpvError("A selected video is not on the SD card.")
        if not selected:
            raise FpvError("No videos selected.")

        used = 0
        if not no_blackbox:
            try:
                msp, identity = find_flight_controller(port)
            except MspError as exc:
                raise FpvError(f"{exc} Use --no-blackbox to import without the drone.") from exc
            out(f"    Drone: {identity} on {msp.port}")
            check_cancelled()
            summary = msp.flash_summary()
            if not summary.supported:
                raise FpvError("This drone has no blackbox flash.")
            if not summary.ready:
                erase_pending = True
                raise FpvError("The blackbox flash is not ready. An erase may be in progress.")
            used = summary.used
            out(f"    Blackbox flash used: {used / 1e6:.2f} MB of {summary.total / 1e6:.0f} MB")

        if single_flight and (len(card_videos) != 1 or not used or already_imported(cfg, selected[0])):
            raise FpvError("Auto requires one new clip and a non-empty blackbox.")
        originals = [file_stamp(video) for video in selected]

        folder = cfg.videos_dir / f"flight_{datetime.now():%Y-%m-%d_%H%M%S}"
        # Discovery skips hidden folders, so it cannot pick up a partly verified import.
        staging = folder.with_name(f".{folder.name}.part")
        cfg.videos_dir.mkdir(parents=True, exist_ok=True)
        copies = [(video, staging / name, video.stat().st_size)
                  for video, name in zip(selected, _destination_names(selected), strict=True)]
        needed = sum(size for _, _, size in copies) + used
        free = shutil.disk_usage(cfg.videos_dir).free
        if needed > free:
            raise FpvError(f"Not enough free space in {cfg.videos_dir}. Need {needed:,} bytes, have {free:,}.")
        if handle_sigint:
            signal.signal(signal.SIGINT, interrupt)
        check_cancelled()
        require_new(folder)
        staging.mkdir()

        try:
            out(f"Flight folder: {folder}")
            _fill_flight_folder(msp, used, copies, staging, out, progress, status,
                                lambda: release_card() if keep else None, cancelled, check_cancelled)
            erase_flash = False
            # The caller can only limit erasure to what its button showed.
            if used and not keep and not keep_flash:
                index = imported_video_index(cfg) if skipped else {}
                erase_flash = may_erase_flash(selected, skipped, lambda video: already_imported(cfg, video, index=index))
                if not erase_flash:
                    out("Keeping blackbox flash: unimported videos on the SD card may need its logs.")
            out("Kept the originals (--keep)." if keep else "Preparing for the next flight")
            check_cancelled()
            require_new(folder)
            staging.rename(folder)
        except BaseException:
            # The executor joined the workers, so none can still write into this folder.
            try:
                shutil.rmtree(staging)
            except OSError as cleanup_error:
                out(f"Import interrupted. Cannot remove the temporary folder {staging}: {cleanup_error}")
            raise

        check_cancelled()
        if not keep:
            # The card may have changed during the blackbox download.
            try:
                changed = [file_stamp(video) for video in selected] != originals
            except OSError:
                changed = True
            if changed or (single_flight and find_dvr_videos(cfg, root)[1] != selected):
                raise FpvError(f"The card changed during the import. Verified copies are in {folder}.")
            status(Device.CARD, Phase.ERASING)
            check_cancelled()
            for video in selected:
                try:
                    video.unlink()
                except OSError as exc:
                    raise FpvError(f"Cannot delete {video} from the SD card: {exc}. Verified copies are in {folder}.") from exc
                erased = True
                report_event(ClipDeleted(video))
            release_card()
            if erase_flash and msp is not None:
                status(Device.DRONE, Phase.ERASING)
                out("    Erasing blackbox flash (the drone stops responding for a few seconds)")
                erase_pending = True
                try:
                    msp.erase_flash(tick=lambda s: out(f"    ... {s:.0f} s") if int(s) % 5 == 0 else None)
                except MspError as exc:
                    raise FpvError(f"{exc} Verified copies are in {folder}.") from exc
                erase_pending = False
                report_event(FlashEmpty())
    except KeyboardInterrupt:
        cancelled.set()
        raise
    except ImportFailure:
        raise
    except Exception as exc:
        detail = f"Cannot import into {cfg.videos_dir}: {exc}" if isinstance(exc, OSError) else str(exc)
        raise ImportFailure(detail or type(exc).__name__, erased=erased) from exc
    finally:
        try:
            if msp is not None:
                try:
                    msp.close()
                except OSError as exc:
                    raise ImportFailure(f"Cannot close the drone port: {exc}", erased=erased) from exc
                if not erase_pending:
                    out("Drone: safe to unplug")
                    status(Device.DRONE, Phase.SAFE)
        finally:
            if handle_sigint:
                signal.signal(signal.SIGINT, signal.default_int_handler)
    out(f"Import complete: {folder}")
    return ImportResult(folder, needs_link=bool(used and len(selected) > 1))
