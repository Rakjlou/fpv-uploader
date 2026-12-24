"""What the synchronization computed, for a display that replays it.

sync.py hands these to JobObserver.sync as it goes, so the ground station draws the real evidence
instead of computing the sync a second time. Every array belongs to its item: nothing is shared with a
buffer that the algorithm reuses. This module stays free of OpenCV and only describes the data.
"""
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np


@dataclass(frozen=True)
class FlowSample:
    """One frame pair out of every SAMPLE_FRAMES, plus the image motion since the previous sample."""

    frame: "np.ndarray"       # downscaled gray frame, uint8 (height, width)
    p0: "np.ndarray"          # tracked points (n, 2) in `frame` pixels
    p1: "np.ndarray"          # the same points in the next frame
    inlier: "np.ndarray"      # bool (n,), kept by the affine fit
    mask: tuple[float, float]  # fraction of the height in which points are tracked
    time: float               # video time of this frame (s)
    dx: float                 # px, NaN without an affine motion
    dy: float                 # px
    roll: float               # degrees
    times: "np.ndarray"       # video time (s) of each usable pair since the previous sample
    rates: "np.ndarray"       # their image motion per second, one row per gyro axis (roll, pitch, yaw)


@dataclass(frozen=True)
class SearchTrace:
    cycle: int
    cycles: int
    heat: "np.ndarray"        # float32 (drift rates, columns), the highest score in each offset column
    edges: "np.ndarray"       # offset (s) at the edges of the columns, columns + 1 values
    drifts: "np.ndarray"      # s/s
    winner: tuple[float, float, float]        # offset (s), drift (s/s), score
    rival: tuple[float, float] | None         # offset (s), drift (s/s) of the runner-up
    ratio: float
    min_ratio: float


@dataclass(frozen=True)
class RefineTrace:
    cycle: int
    cycles: int
    candidates: "np.ndarray"  # (k, 3): each successive best offset (s), drift (s/s), score; the last is kept
    start: float              # one representative 10 s window, in video time (s)
    end: float
    times: "np.ndarray"       # video time of its frame pairs
    image: "np.ndarray"       # image motion rates (3, n)
    gyro: "np.ndarray"        # gyro rates (3, n) under the refined clock


@dataclass(frozen=True)
class VerifyTrace:
    cycle: int
    cycles: int
    windows: "np.ndarray"     # (n, 3): start (s), end (s), residual (s) or NaN when too smooth to judge
    shifts: "np.ndarray"      # s, the corrections tried near the clock
    scores: "np.ndarray"      # (n, len(shifts)): each window's score at each correction
    limit: float              # s, largest residual that agrees
    video_end: float          # s
    sd: float | None          # s, None when verification failed
    agreeing: int | None
