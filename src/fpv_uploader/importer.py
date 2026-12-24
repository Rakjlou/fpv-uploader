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
from collections.abc import Callable
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event, current_thread, main_thread

from .blackbox import BlackboxError, read_logs
from .config import Config
from .console import ProgressFn
from .errors import FpvError
from .media import is_hidden, natural_key
from .msp import CHUNK, Msp, MspError, find_flight_controller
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
        raise FpvError("No DVR SD card detected (a removable volume with a DCIM folder).")
    if len(found) > 1:
        raise FpvError("Multiple SD cards detected: " + ", ".join(str(r) for r, _ in found) + ". Specify --sd.")
    return found[0]


def _destination_names(videos: list[Path]) -> list[str]:
    original = [video.name for video in videos]
    reserved = {BLACKBOX_NAME.casefold()}
    if len(reserved.union(name.casefold() for name in original)) == len(videos) + 1:
        return original
    names = []
    for video in videos:
        prefix = f"{video.parent.name}_{video.stem}"
        name = prefix + video.suffix
        index = 2
        while name.casefold() in reserved:
            name = f"{prefix}_{index}{video.suffix}"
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
    check_cancelled: Callable[[], None],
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
        if done != total or file_sha256(destination, check_cancelled=check_cancelled) != digest.hexdigest():
            raise FpvError(f"The copy of {source} does not match the original. Nothing was erased.")
    except OSError as exc:
        raise FpvError(f"Cannot copy {source}: {exc}") from exc


def _download_logs(
    msp: Msp, used: int, destination: Path, out: Callable[[str], None], progress: ProgressFn | None,
    check_cancelled: Callable[[], None],
) -> None:
    def update(done: int, total: int) -> None:
        if progress:
            progress(done, total)
        check_cancelled()

    out("Downloading blackbox logs over USB (about 90 KB/s)")
    check_cancelled()
    data = msp.download_flash(used, update)
    check_cancelled()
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
        raise FpvError(f"{corrupt} corrupt blackbox frame(s). Nothing was erased.")
    logs = [log for log in logs if len(log.main)]
    if not logs:
        raise FpvError("The blackbox flash contains no usable logs. Nothing was erased. Use --no-blackbox to import only the videos.")
    duration = sum((log.main[-1, 1] - log.main[0, 1]) / 1e6 for log in logs)
    cut_tails = sum(log.cut_tail for log in logs)
    if cut_tails:
        out(f"    {cut_tails} log(s) cut by a power loss: last frame dropped")
    out(f"    {len(logs)} log(s), {duration:.0f} s of flight, decoding verified")


def _release_card(root: Path, out: Callable[[str], None]) -> None:
    try:
        if sys.platform == "darwin" and root.is_mount():
            result = subprocess.run(
                ["diskutil", "eject", str(root)], capture_output=True, text=True, errors="replace", timeout=EJECT_TIMEOUT,
            )
            if result.returncode == 0:
                out("SD card: safe to remove")
                return
            detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
            out(f"Warning: cannot eject the SD card: {detail}")
    except (OSError, subprocess.SubprocessError) as exc:
        out(f"Warning: cannot eject the SD card: {exc}")
    out("SD card: eject it before removing it")


def _fill_flight_folder(
    msp: Msp | None, used: int, copies: list[tuple[Path, Path, int]], folder: Path,
    out: Callable[[str], None], progress: Callable[[str, str], ProgressFn] | None,
    videos_verified: Callable[[], None], cancelled: Event, check_cancelled: Callable[[], None],
) -> None:
    def copy_videos() -> None:
        update = progress("Video", "B") if progress else None
        total = sum(size for _, _, size in copies)
        copied = 0

        def update_total(done: int, _: int) -> None:
            if update is not None:
                update(copied + done, total)

        for source, destination, size in copies:
            check_cancelled()
            out(f"Copying video {source.name} ({size / 1e6:.0f} MB)")
            _copy_verified(source, destination, size, update_total, check_cancelled)
            copied += size
            out("    Copy verified (SHA-256)")
        check_cancelled()
        videos_verified()

    with ThreadPoolExecutor(max_workers=2) as workers:
        try:
            pending = {workers.submit(copy_videos)}
            if used and msp is not None:
                update_flash = progress("Blackbox", "B") if progress else None
                pending.add(workers.submit(
                    _download_logs, msp, used, folder / BLACKBOX_NAME, out, update_flash, check_cancelled,
                ))
            while pending:
                done, pending = wait(pending, timeout=POLL_SECONDS, return_when=FIRST_EXCEPTION)
                for finished in done:
                    finished.result()
                check_cancelled()
        except BaseException:
            cancelled.set()
            raise


def run_import(
    cfg: Config,
    *,
    keep: bool = False,
    no_blackbox: bool = False,
    port: str | None = None,
    card: Path | None = None,
    out: Callable[[str], None] = print,
    progress: Callable[[str, str], ProgressFn] | None = None,
    cancelled: Event | None = None,
) -> ImportResult:
    """Verify all copies before erasing. Honor the event and Ctrl+C until the first deletion starts."""
    cancelled = cancelled if cancelled is not None else Event()
    interrupted = False

    def interrupt(*_) -> None:
        # Defer Ctrl+C so it cannot interrupt thread startup or joining.
        nonlocal interrupted
        interrupted = True

    def check_cancelled() -> None:
        if interrupted or cancelled.is_set():
            cancelled.set()
            raise FpvError("Import cancelled. Nothing was erased.")

    handle_sigint = current_thread() is main_thread() and signal.getsignal(signal.SIGINT) is signal.default_int_handler
    msp = None
    erase_pending = False
    try:
        check_cancelled()
        out("Looking for the SD card" if no_blackbox else "Looking for the drone and SD card")
        root, videos = find_dvr_videos(cfg, card)
        out(f"    SD card: {root} ({len(videos)} video(s))")
        check_cancelled()
        if not videos:
            raise FpvError("No video on the SD card. Nothing was imported or erased.")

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
                raise FpvError("The blackbox flash is not ready. An erase may be in progress.")
            used = summary.used
            out(f"    Blackbox flash used: {used / 1e6:.2f} MB of {summary.total / 1e6:.0f} MB")

        folder = cfg.videos_dir / f"flight_{datetime.now():%Y-%m-%d_%H%M%S}"
        # Discovery skips hidden folders, so it cannot pick up a partly verified import.
        staging = folder.with_name(f".{folder.name}.part")
        cfg.videos_dir.mkdir(parents=True, exist_ok=True)
        copies = [(video, staging / name, video.stat().st_size)
                  for video, name in zip(videos, _destination_names(videos), strict=True)]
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
            _fill_flight_folder(msp, used, copies, staging, out, progress,
                                lambda: _release_card(root, out) if keep else None, cancelled, check_cancelled)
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
            for video in videos:
                try:
                    video.unlink()
                except OSError as exc:
                    raise FpvError(f"Cannot delete {video} from the SD card: {exc}. Verified copies are in {folder}.") from exc
                out(f"    Deleted {video.name} from the SD card")
            _release_card(root, out)
            if used and msp is not None:
                out("    Erasing blackbox flash (the drone stops responding for a few seconds)")
                erase_pending = True
                try:
                    msp.erase_flash(tick=lambda s: out(f"    ... {s:.0f} s") if int(s) % 5 == 0 else None)
                except MspError as exc:
                    raise FpvError(f"{exc} Verified copies are in {folder}.") from exc
                erase_pending = False
                out("    Blackbox flash is empty")
    except KeyboardInterrupt:
        cancelled.set()
        raise
    except OSError as exc:
        raise FpvError(f"Cannot import into {cfg.videos_dir}: {exc}") from exc
    finally:
        try:
            if msp is not None:
                msp.close()
                if not erase_pending:
                    out("Drone: safe to unplug")
        finally:
            if handle_sigint:
                signal.signal(signal.SIGINT, signal.default_int_handler)
    out(f"Import complete: {folder}")
    return ImportResult(folder, needs_link=bool(used and len(videos) > 1))
