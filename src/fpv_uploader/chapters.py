"""Chapitres YouTube tirés des vols (un journal blackbox = un armement).

Règles YouTube : premier chapitre à 0:00, au moins 3 chapitres, chacun d'au moins 10 s.
Les armements de moins de 10 s (armement au sol, crash flip) ne donnent pas de chapitre.
"""
import math
from collections.abc import Callable

from .console import format_clock
from .flightdata import Flight
from .sync import ClockModel

MIN_CHAPTER = 10.0


def build_chapters(
    flights: list[Flight], clock: ClockModel, duration: float, intro: str, title_for: Callable[[int], str]
) -> list[tuple[int, str]]:
    """Liste (seconde de début, titre), ou liste vide si les règles de YouTube ne peuvent pas être respectées."""
    starts = []
    for flight in flights:
        v0 = max(0.0, (flight.start - clock.offset) / (1 + clock.drift))
        v1 = min(duration, (flight.end - clock.offset) / (1 + clock.drift))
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
    while chapters and duration - chapters[-1][0] < MIN_CHAPTER:
        chapters.pop()
    return chapters if len(chapters) >= 3 else []


def format_chapters(chapters: list[tuple[int, str]]) -> str:
    return "\n".join(f"{format_clock(start)} {title}" for start, title in chapters)
