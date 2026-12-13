"""Import a flight's DVR video and blackbox logs into a new flight folder.

The importer verifies the copies before erasing anything. Unless you pass --keep, it then deletes the video
from the SD card and erases the drone's blackbox flash so the next flight starts with empty flash.
"""
import hashlib
import os
import shutil
import string
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from .blackbox import BlackboxError, decode_file
from .config import Config
from .console import ProgressFn
from .errors import FpvError
from .media import is_hidden, natural_key
from .msp import Msp, MspError, find_flight_controller
from .state import file_sha256

COPY_CHUNK = 4 * 1024 * 1024
DRIVE_REMOVABLE = 2
MACOS_VOLUMES = Path("/Volumes")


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
    extensions = {extension.casefold() for extension in cfg.video_extensions}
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


def _copy_verified(source: Path, destination: Path, progress: ProgressFn | None) -> None:
    """Compute the SHA-256 digest while copying, then read the copy back to compare digests."""
    part = destination.with_name(destination.name + ".part")
    total = source.stat().st_size
    digest = hashlib.sha256()
    done = 0
    try:
        with source.open("rb") as src, part.open("wb") as dst:
            while chunk := src.read(COPY_CHUNK):
                dst.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress is not None:
                    progress(done, total)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(part, destination)
    except OSError as exc:
        part.unlink(missing_ok=True)
        raise FpvError(f"Cannot copy {source}: {exc}") from exc
    if done != total or file_sha256(destination) != digest.hexdigest():
        raise FpvError(f"The copy of {source} does not match the original. Nothing was erased.")


def _download_logs(msp: Msp, destination: Path, out: Callable[[str], None], progress: ProgressFn | None) -> int:
    summary = msp.flash_summary()
    if not summary.supported:
        raise FpvError("This drone has no blackbox flash.")
    if not summary.ready:
        raise FpvError("The blackbox flash is not ready. An erase may be in progress.")
    out(f"    Blackbox flash used: {summary.used / 1e6:.2f} MB of {summary.total / 1e6:.0f} MB")
    if summary.used == 0:
        return 0
    data = msp.download_flash(summary.used, progress)
    # Verify that the size is stable, the first and last bytes match, and all frames decode without corruption
    if msp.flash_summary().used != summary.used:
        raise FpvError("The blackbox flash changed during the download.")
    tail = max(0, len(data) - 4096)
    if msp.read_flash(0, len(data[:4096])) != data[:4096] or msp.read_flash(tail, len(data) - tail) != data[tail:]:
        raise FpvError("The data read back from the blackbox flash differs from the download.")
    part = destination.with_name(destination.name + ".part")
    part.write_bytes(data)
    os.replace(part, destination)
    if destination.read_bytes() != data:
        raise FpvError(f"The data written to {destination} does not match the download.")
    try:
        logs = decode_file(destination)
    except BlackboxError as exc:
        raise FpvError(f"Cannot read the downloaded blackbox logs: {exc}") from exc
    corrupt = sum(log.corrupt_frames for log in logs)
    if corrupt:
        raise FpvError(f"{corrupt} corrupt blackbox frame(s). Nothing was erased.")
    duration = sum((log.main[-1, 1] - log.main[0, 1]) / 1e6 for log in logs)
    cut_tails = sum(log.cut_tail for log in logs)
    if cut_tails:
        out(f"    {cut_tails} log(s) cut by a power loss: last frame dropped")
    out(f"    {len(logs)} log(s), {duration:.0f} s of flight, decoding verified")
    return len(logs)


def _fill_flight_folder(msp: Msp, videos: list[Path], folder: Path, out: Callable[[str], None],
                        progress: Callable[[str, str], ProgressFn] | None) -> int:
    """Download the blackbox logs and copy the video into the flight folder. Return the log count."""
    out("Downloading blackbox logs over USB (about 90 KB/s)")
    n_logs = _download_logs(msp, folder / "blackbox.bbl", out, progress("Blackbox", "B") if progress else None)
    if not videos:
        raise FpvError("No video on the SD card. Nothing was imported or erased."
                       if n_logs else "No video on the SD card and no blackbox logs on the drone. Nothing to import.")
    video = videos[0]
    out(f"Copying video {video.name} ({video.stat().st_size / 1e6:.0f} MB)")
    _copy_verified(video, folder / video.name, progress("Video", "B") if progress else None)
    out("    Copy verified (SHA-256)")
    return n_logs


def run_import(
    cfg: Config,
    *,
    keep: bool = False,
    port: str | None = None,
    card: Path | None = None,
    out: Callable[[str], None] = print,
    progress: Callable[[str, str], ProgressFn] | None = None,
) -> Path:
    out("Looking for the drone and SD card")
    msp, identity = find_flight_controller(port)
    with msp:
        out(f"    Drone: {identity} on {msp.port}")
        root, videos = find_dvr_videos(cfg, card)
        out(f"    SD card: {root} ({len(videos)} video(s))")
        if len(videos) > 1:
            raise FpvError(
                "The SD card contains multiple videos. A flight folder can contain only one video. "
                "Import the videos manually. Nothing was copied or erased.")

        folder = cfg.videos_dir / f"flight_{datetime.now():%Y-%m-%d_%H%M%S}"
        try:
            folder.mkdir(parents=True)
        except OSError as exc:
            raise FpvError(f"Cannot create {folder}: {exc}") from exc
        out(f"Flight folder: {folder}")

        try:
            n_logs = _fill_flight_folder(msp, videos, folder, out, progress)
        except BaseException:
            # Nothing has been erased yet. An incomplete folder would block the next upload.
            shutil.rmtree(folder, ignore_errors=True)
            out(f"Import interrupted. Removed {folder.name}. The SD card and the drone's blackbox flash are intact.")
            raise

        if keep:
            out("Kept the SD card video and the drone's blackbox flash (--keep).")
            return folder

        out("Preparing for the next flight")
        try:
            videos[0].unlink()
        except OSError as exc:
            raise FpvError(f"Cannot delete {videos[0]} from the SD card: {exc}") from exc
        out(f"    Deleted {videos[0].name} from the SD card")
        if n_logs:
            out("    Erasing blackbox flash (the drone stops responding for a few seconds)")
            try:
                msp.erase_flash(tick=lambda s: out(f"    ... {s:.0f} s") if int(s) % 5 == 0 else None)
            except MspError as exc:
                raise FpvError(f"{exc} The files were successfully copied to {folder}.") from exc
            out("    Blackbox flash is empty")
    out(f"Import complete: {folder}")
    return folder
