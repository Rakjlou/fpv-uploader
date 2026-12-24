"""YouTube chapters from flights, where each blackbox log covers one arming.

YouTube requires at least three chapters of at least 10 s each, starting at 0:00.
Arming periods under 10 s (arming on the ground, crash flips) do not get a chapter.
"""
import math
from collections.abc import Callable

from .console import format_clock
from .flightdata import Flight
from .sync import ClockModel
from .trim import Timeline

MIN_CHAPTER = 10.0


def build_chapters(
    flights: list[Flight], clock: ClockModel, duration: float, intro: str, title_for: Callable[[int], str],
    *, timeline: Timeline | None = None,
) -> list[tuple[int, str]]:
    """Return (start second, title) pairs, or an empty list if YouTube's requirements cannot be met."""
    starts = []
    for flight in flights:
        v0 = max(0.0, clock.to_video(flight.start))
        v1 = min(duration, clock.to_video(flight.end))
        if timeline is not None:
            v0, v1 = timeline.to_output(v0), timeline.to_output(v1)
        if v1 - v0 >= MIN_CHAPTER:
            starts.append(int(math.floor(v0)))
    chapters: list[tuple[int, str]] = []
    for number, start in enumerate(starts, start=1):
        title = title_for(number)
        if not chapters:
            chapters.append((0, title) if start < MIN_CHAPTER else (0, intro))
            if start < MIN_CHAPTER:
                continue
        if start - chapters[-1][0] >= MIN_CHAPTER:
            chapters.append((start, title))
    output_duration = timeline.duration if timeline is not None else duration
    while chapters and output_duration - chapters[-1][0] < MIN_CHAPTER:
        chapters.pop()
    return chapters if len(chapters) >= 3 else []


def format_chapters(chapters: list[tuple[int, str]]) -> str:
    return "\n".join(f"{format_clock(start)} {title}" for start, title in chapters)
