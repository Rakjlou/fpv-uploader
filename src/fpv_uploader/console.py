"""Affichage de la progression des étapes longues dans la console."""
import sys
import time
from collections.abc import Callable

ProgressFn = Callable[[int, int], None]
BAR = 24


def format_clock(seconds: int) -> str:
    """m:ss, ou h:mm:ss au-delà d'une heure (format des chapitres YouTube)."""
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def progress(label: str, unit: str = "", stream=None) -> ProgressFn:
    """Barre de progression réécrite sur place dans un terminal, une ligne tous les 10 % sinon."""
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
            if not finished and now - state["last"] < 0.2:
                return
            state["last"] = now
            filled = int(round(frac * BAR))
            bar = "█" * filled + "░" * (BAR - filled)
            detail = f"{done}/{total} {unit}".rstrip() if unit else ""
            speed = f"{rate:.0f} {unit}/s" if unit and rate else ""
            eta = f"reste {format_clock(round((total - done) / rate))}" if rate and not finished else format_clock(round(elapsed))
            line = f"    {label:<14} {bar} {frac * 100:3.0f} %  {detail}  {speed}  {eta}"
            stream.write("\r" + line.rstrip() + " " * 4)
            if finished:
                stream.write("\n")
            stream.flush()
        else:
            decile = int(frac * 10)
            if decile != state["decile"] or finished:
                state["decile"] = decile
                stream.write(f"    {label} : {frac * 100:3.0f} %\n")
                stream.flush()
        if finished:
            state["done"] = True

    return update
