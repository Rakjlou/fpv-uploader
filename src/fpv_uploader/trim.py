"""Use synced blackbox samples to find flying runs on the video frame grid.

Low throttle alone does not mean the drone is on the ground: a long dive can
coast for many seconds. Between two powered phases of an arming, only a still
gyro proves a landing. Bridge brief throttle chops, discard short attempts, and
keep enough footage around each run to show takeoff and landing or crash. Keep
footage after an incomplete log until another arming gives us evidence again.
"""
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from .flightdata import Flight, true_runs

if TYPE_CHECKING:
    from .sync import ClockModel

MIN_THROTTLE = 0.15       # Stick fraction (0..1) above low throttle on the ground.
MIN_RPM = 8000            # Mean RPM of the four motors, above idle even if throttle is raised.
MAX_THROTTLE_CHOP = 3.0   # Seconds. Outdoor freestyle dives can coast for over 2 s. A 1 s gap cut real flight.
STILL_GYRO = 10.0         # °/s on every axis. Armed on the ground reads about 1.5, a coasting dive about 50.
MIN_STILL = 3.0           # Seconds below STILL_GYRO that prove a landing. Real dives stay below it for 1.1 s at most.
MIN_FLIGHT = 8.0          # Seconds. Shorter runs are usually crash flips or failed takeoffs.
LEAD_IN = 1.5             # Seconds of context before takeoff.
LEAD_OUT = 2.0            # Seconds to show the landing or crash and its aftermath.
MIN_CUT = 2.0             # Seconds. Keep short gaps, including at the edges, to avoid needless jumps.


@dataclass(frozen=True)
class Timeline:
    """Half-open source frame ranges in playback order on a constant frame grid."""

    keep: tuple[tuple[int, int], ...]
    n_source: int
    fps: int

    @property
    def n_output(self) -> int:
        return sum(b - a for a, b in self.keep)

    @property
    def has_cuts(self) -> bool:
        return self.n_output != self.n_source

    @property
    def duration(self) -> float:
        return self.n_output / self.fps

    def source_frames(self) -> np.ndarray:
        return np.concatenate([np.arange(a, b) for a, b in self.keep])

    def to_output(self, seconds: float) -> float:
        """Map source time to output time, collapsing cuts to a single time."""
        offset = 0
        for a, b in self.keep:
            # Compare in seconds so a rounded frame timestamp still lands on the cut point.
            if seconds <= a / self.fps:
                break
            if seconds < b / self.fps:
                return (offset + (seconds * self.fps - a)) / self.fps
            offset += b - a
        return offset / self.fps

    def to_source(self, seconds: float) -> float:
        """Map output time back to source time, using the next kept frame at a cut."""
        offset = 0
        for a, b in self.keep:
            end = offset + b - a
            if seconds < end / self.fps:
                return a / self.fps + (seconds - offset / self.fps)
            offset = end
        return self.keep[-1][1] / self.fps

    @property
    def cuts(self) -> tuple[tuple[int, int], ...]:
        starts = (0, *(b for _, b in self.keep))
        ends = (*(a for a, _ in self.keep), self.n_source)
        return tuple((a, b) for a, b in zip(starts, ends) if a < b)


def _join(ranges: list[tuple[int, int]], min_gap: float) -> list[tuple[int, int]]:
    joined: list[tuple[int, int]] = []
    for start, end in ranges:
        if joined and start - joined[-1][1] < min_gap:
            previous_start, previous_end = joined[-1]
            joined[-1] = (previous_start, max(previous_end, end))
        else:
            joined.append((start, end))
    return joined


def _fill_dives(moving: np.ndarray, gyro: np.ndarray, fps: int) -> np.ndarray:
    """Count low throttle between powered frames as flight, except where the gyro proves a landing.

    Low throttle before the first powered frame or after the last one stays idle:
    crash flips and crashes shake the gyro without flying.
    """
    airborne = np.logical_or.accumulate(moving) & np.logical_or.accumulate(moving[::-1])[::-1]
    still = airborne & ~moving & (np.abs(gyro).max(axis=1) < STILL_GYRO)
    for start, end in true_runs(still):
        if end - start >= MIN_STILL * fps:
            airborne[start:end] = False
    return airborne


def build_timeline(flights: list[Flight], clock: "ClockModel", n_source: int, fps: int) -> Timeline | None:
    """Return the footage to keep, or None if no flying run qualified."""
    fc = np.asarray(clock.to_fc(np.arange(n_source) / fps))
    flying = np.zeros(n_source, dtype=bool)
    for flight in flights:
        inside, nearest = flight.samples_at(fc)
        if flight.sticks is None:
            flying[inside] = True
        else:
            moving = flight.sticks[nearest, 1] > MIN_THROTTLE
            if flight.rpm is not None:
                moving &= flight.rpm[nearest].mean(axis=1) > MIN_RPM
            flying[inside] |= _fill_dives(moving, flight.gyro[nearest], fps)

    runs = _join(list(true_runs(flying)), MAX_THROTTLE_CHOP * fps)
    keep = [
        (max(0, a - round(LEAD_IN * fps)), min(n_source, b + round(LEAD_OUT * fps)))
        for a, b in runs if b - a >= MIN_FLIGHT * fps
    ]
    if not keep:
        return None

    # A truncated log cannot tell us whether the drone flew after logging stopped.
    for i, flight in enumerate(flights):
        if not flight.ended_cleanly:
            start = int(np.searchsorted(fc, flight.start))
            end = int(np.searchsorted(fc, flights[i + 1].start)) if i + 1 < len(flights) else n_source
            if start < end:
                keep.append((start, end))

    # The zero-length edge ranges fill short gaps at the start and end too.
    joined = _join([(0, 0), *sorted(keep), (n_source, n_source)], MIN_CUT * fps)
    return Timeline(tuple((a, b) for a, b in joined if a < b), n_source, fps)
