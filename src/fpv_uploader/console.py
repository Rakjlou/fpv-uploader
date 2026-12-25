"""Show render progress or coordinated progress for the two import devices."""
import sys
import time
from collections.abc import Callable
from pathlib import Path
from threading import Lock

ProgressFn = Callable[[int, int], None]
BAR = 24
IMPORT_BAR = 12
REFRESH_SECONDS = 0.2


def format_clock(seconds: int) -> str:
    """Format as m:ss, or h:mm:ss from one hour onward, for YouTube chapters."""
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def parse_clock(stamp: str) -> int | None:
    units = stamp.split(":")
    if 2 <= len(units) <= 3 and all(unit.isdecimal() and len(unit) <= 3 for unit in units):
        return sum(int(unit) * 60 ** k for k, unit in enumerate(reversed(units)))
    return None


class JobObserver:
    """Observe the current stage and provide a cancellation checkpoint."""

    # The sync builds its trace items only for an observer that shows them.
    wants_sync = False
    wants_preview = False

    def sync(self, item: object) -> None:
        """Receive one item of sync_trace.py."""

    def stage(self, name: str) -> None:
        pass

    def progress(self, done: int, total: int) -> None:
        pass

    def message(self, text: str) -> None:
        pass

    def preview(self, source: Path, seconds: float, frames: object | None = None) -> None:
        """Offer the current output time and optional overlay for a live preview."""

    def check(self) -> None:
        pass


class ConsoleObserver(JobObserver):
    BARS = {"OPTICAL FLOW": ("Optical flow", "frames"), "FRAMES": ("Rendering", "frames"),
            "UPLOAD": ("YouTube upload", "B")}

    def __init__(self, message: Callable[[str], None] = print) -> None:
        self.message = message

    def stage(self, name: str) -> None:
        bar = self.BARS.get(name)
        self.progress = progress(*bar) if bar else super().progress


def _bar(frac: float, width: int) -> str:
    filled = round(frac * width)
    return "█" * filled + "░" * (width - filled) + f" {frac * 100:3.0f}%"


def progress(label: str, unit: str = "", stream=None) -> ProgressFn:
    """Update the progress bar in place in a terminal, or print a line every 10% elsewhere."""
    stream = stream or sys.stdout
    interactive = stream.isatty()
    start = time.monotonic()
    state = {"last": 0.0, "decile": -1, "done": False}

    def update(done: int, total: int) -> None:
        if state["done"]:
            return
        now = time.monotonic()
        finished = total > 0 and done >= total
        frac = min(1.0, done / total) if total > 0 else 0.0
        elapsed = now - start
        rate = done / elapsed if elapsed > 0 else 0.0
        if interactive:
            if not finished and now - state["last"] < REFRESH_SECONDS:
                return
            state["last"] = now
            detail = f"{done}/{total} {unit}".rstrip() if unit else ""
            speed = f"{rate:.0f} {unit}/s" if unit and rate else ""
            eta = f"{format_clock(round((total - done) / rate))} remaining" if rate and not finished else format_clock(round(elapsed))
            line = f"    {label:<14} {_bar(frac, BAR)}  {detail}  {speed}  {eta}"
            stream.write("\r" + line.rstrip() + " " * 4)
            if finished:
                stream.write("\n")
            stream.flush()
        else:
            decile = int(frac * 10)
            if decile != state["decile"] or finished:
                state["decile"] = decile
                stream.write(f"    {label}: {frac * 100:3.0f}%\n")
                stream.flush()
        if finished:
            state["done"] = True

    return update


class ImportConsole:
    """Keep both devices on one terminal line and serialize messages and progress."""

    def __init__(self, stream=None) -> None:
        self.stream = stream or sys.stdout
        self.interactive = self.stream.isatty()
        self.lock = Lock()
        self.bars: dict[str, str] = {}
        self.width = 0

    def message(self, message: str) -> None:
        with self.lock:
            if self.width:
                self.stream.write("\r" + " " * self.width + "\r")
                self.width = 0
            print(message, file=self.stream, flush=True)

    def progress(self, label: str, unit: str = "") -> ProgressFn:
        if not self.interactive:
            update = progress(label, unit, self.stream)

            def update_lines(done: int, total: int) -> None:
                with self.lock:
                    update(done, total)

            return update_lines

        start = time.monotonic()
        last = float("-inf")

        def update_bar(done: int, total: int) -> None:
            nonlocal last
            with self.lock:
                now = time.monotonic()
                finished = done >= total
                if not finished and now - last < REFRESH_SECONDS:
                    return
                last = now
                frac = min(1.0, done / total) if total else 1.0
                elapsed = now - start
                eta = f"{format_clock(round((total - done) * elapsed / done))} remaining" if done and not finished else format_clock(round(elapsed))
                self.bars[label] = f"{label} {_bar(frac, IMPORT_BAR)}  {eta}"
                line = "    " + "  |  ".join(self.bars.values())
                self.stream.write("\r" + line.ljust(self.width))
                self.width = len(line)
                if finished:
                    del self.bars[label]
                    if not self.bars:
                        self.stream.write("\n")
                        self.width = 0
                self.stream.flush()

        return update_bar
