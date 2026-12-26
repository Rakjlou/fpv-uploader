"""Automatically synchronize video with blackbox logs.

Compare image motion (optical flow between consecutive frames) with readings from the drone's gyroscope.
Yaw corresponds to horizontal translation, pitch to vertical translation, and roll to image rotation.
Find the clock model t_fc = (1 + drift) * t_video + offset that maximizes correlation.

1. Search all possible offsets globally with no initial guess, using FFT-based Pearson correlation.
2. Refine both ends of the clock model together using exact frame intervals.
3. Check the fitted clock against local peaks in sliding 10-second windows within each log.
If any step fails, raise an error to avoid producing a video with unreliable synchronization.
"""
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import cache
from itertools import product
from pathlib import Path

import cv2
import numpy as np

from .console import JobObserver
from .errors import FpvError
from .flightdata import Flight
from .media import run_ffprobe
from .sync_trace import FlowSample, RefineTrace, SearchTrace, VerifyTrace

FLOW_W, FLOW_H = 360, 288
TRACKED_BAND = (0.08, 0.72)    # fraction of the frame height between the top strip and the bottom OSD block
MAX_PAIR_GAP = 0.12            # maximum gap between consecutive frames (s)
BIN = 0.02                     # global search step (s)
DRIFTS = np.arange(-0.005, 0.00501, 0.0005)  # tested drift rates (s/s), spanning ±5 ms/s
MIN_OVERLAP_S = 20.0           # minimum overlap between video and logs for correlation (s)
MIN_PEAK_RATIO = 1.3           # best peak divided by the best competing peak more than 1 s away, discounted by overlap
MAX_DRIFT = 0.006              # s/s, allow 1 ms/s beyond the coarse search in either direction
MIN_PAIRS = 40                 # usable frame intervals for an exact correlation
WINDOW = 10.0
WINDOW_STEP = 5.0
WINDOW_SHIFTS = np.arange(-300, 301, 2) / 1000  # s, corrections to the fitted clock
DISTANT_SHIFTS = np.r_[-1000:-300:10, 310:1001:10] / 1000  # s, look for larger time jumps
ALL_SHIFTS = np.r_[WINDOW_SHIFTS, DISTANT_SHIFTS]  # s, near and distant shifts in the order of np.r_[local, distant]
MIN_WINDOW_SCORE = 1.5        # sum of |r| across the three axes within a window
MIN_WINDOW_SHARPNESS = 1.8     # peak score divided by the surrounding median score
MIN_WINDOWS = 3
MIN_VERIFIED_SPAN = 0.5        # limit extrapolation to twice the span of agreeing windows
MAX_RESIDUAL_STD = 0.020       # s
MAX_RESIDUAL = 0.050           # s
MAX_BIAS = 0.015               # s
MIN_AGREEING = 0.8             # minimum fraction of windows within MAX_RESIDUAL of the model
SAMPLE_FRAMES = 30             # one traced frame pair in this many
SAMPLE_SIZE = (120, 96)        # px, width and height of a traced frame
TRACE_COLUMNS = 400            # offset columns of the traced search, more than a terminal can show


class SyncError(FpvError):
    """Synchronization between video and blackbox logs failed or is unreliable."""


@dataclass
class ClockModel:
    drift: float      # s/s
    offset: float     # s

    def to_fc(self, v: np.ndarray | float) -> np.ndarray | float:
        return v * (1 + self.drift) + self.offset

    def to_video(self, t: np.ndarray | float) -> np.ndarray | float:
        return (t - self.offset) / (1 + self.drift)


def _usable(t0: np.ndarray, t1: np.ndarray, flow: np.ndarray) -> np.ndarray:
    dt = t1 - t0
    return np.isfinite(flow).all(axis=1) & (dt > 0) & (dt < MAX_PAIR_GAP)


def _axis_rates(dx, dy, ang, dt) -> np.ndarray:
    # Gyro axis k (0 roll, 1 pitch, 2 yaw) and its corresponding image motion
    return np.array([ang, dy, dx]) / dt


# ---------------------------------------------------------------------------------------------- optical flow
def _flow_sample(frame, p0, p1, status, inliers, rows: list) -> FlowSample:
    """Describe the last row of `rows`, the pairs since the previous sample, and the points of that pair."""
    scale = np.array(SAMPLE_SIZE, np.float32) / (FLOW_W, FLOW_H)
    start = end = np.empty((0, 2), np.float32)
    kept = np.empty(0, bool)
    if p1 is not None:
        good = status.ravel() == 1
        start, end = (points.reshape(-1, 2)[good] * scale for points in (p0, p1))
        kept = inliers.ravel() == 1 if inliers is not None else np.zeros(len(start), bool)
    pairs = np.array(rows, dtype=float)
    ok = _usable(pairs[:, 0], pairs[:, 1], pairs)
    t0, t1, dx, dy, ang = pairs[ok].T
    time, _, *motion = rows[-1]
    return FlowSample(
        cv2.resize(frame, SAMPLE_SIZE, interpolation=cv2.INTER_AREA), start, end, kept, TRACKED_BAND, float(time),
        *map(float, motion), (t0 + t1) / 2, _axis_rates(dx, dy, ang, t1 - t0).astype(np.float32))


def video_frame_times(ffprobe: Path, video: Path) -> np.ndarray:
    """Presentation timestamps (s) for frames actually present, relative to the first frame.

    Empty AVI packets account for about 15% missing frames.
    The timestamps of frames that are present are reliable and can be used directly for synchronization.
    """
    stdout = run_ffprobe(ffprobe, video, ["-select_streams", "v:0", "-show_entries", "packet=pts_time,size"], "csv=p=0")
    times = []
    for line in stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2 or parts[0] in ("", "N/A"):
            continue
        if int(parts[1]) > 0:
            times.append(float(parts[0]))
    pts = np.array(times)
    if len(pts) < 2 or not np.isfinite(pts).all() or np.any(np.diff(pts) <= 0):
        raise SyncError(f"Cannot read frame timestamps for {video}.")
    # The panels, chapter times and reported start offset all use the first frame as time zero.
    return pts - pts[0]


def compute_flow(
    ffmpeg: Path, video: Path, pts: np.ndarray, observer: JobObserver = JobObserver()
) -> np.ndarray:
    """Motion between consecutive frames, with columns t0, t1, dx (px), dy (px), and angle (°)."""
    observer.check()
    command = [str(ffmpeg), "-nostdin", "-v", "error", "-i", str(video), "-map", "0:v:0", "-fps_mode", "passthrough",
               "-vf", f"scale={FLOW_W}:{FLOW_H},format=gray", "-f", "rawvideo", "-"]
    mask = np.full((FLOW_H, FLOW_W), 255, np.uint8)
    top, bottom = (int(FLOW_H * edge) for edge in TRACKED_BAND)
    mask[bottom:, :] = 0
    mask[:top, :] = 0
    centre = np.array([FLOW_W / 2, FLOW_H / 2])
    size = FLOW_W * FLOW_H
    rows = []
    prev = None
    index = 0
    traced = 0  # rows already sent in a flow sample
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # A damaged stream can fill the error pipe and block the decoder while we wait for the next frame.
    errors = []
    reader = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
    reader.start()
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            img = np.frombuffer(buf, np.uint8).reshape(FLOW_H, FLOW_W)
            if prev is not None and index < len(pts):
                dx = dy = ang = np.nan
                p1 = st = inliers = None
                p0 = cv2.goodFeaturesToTrack(prev, 200, 0.01, 8, mask=mask)
                if p0 is not None and len(p0) >= 12:
                    p1, st, _ = cv2.calcOpticalFlowPyrLK(prev, img, p0, None, winSize=(21, 21), maxLevel=3)
                    good = st.ravel() == 1
                    if good.sum() >= 12:
                        cv2.setRNGSeed(0x5EED)  # reproducible RANSAC
                        m, inliers = cv2.estimateAffinePartial2D(
                            p0[good], p1[good], method=cv2.RANSAC, ransacReprojThreshold=2.0)
                        if m is not None and inliers.sum() >= 10:
                            dx, dy = m[:, :2] @ centre + m[:, 2] - centre
                            ang = float(np.degrees(np.arctan2(m[1, 0], m[0, 0])))
                rows.append((pts[index - 1], pts[index], dx, dy, ang))
                if observer.wants_sync and (index - 1) % SAMPLE_FRAMES == 0:
                    observer.sync(_flow_sample(prev, p0, p1, st, inliers, rows[traced:]))
                    traced = len(rows)
            prev = img
            index += 1
            if index % 30 == 0:
                observer.check()
                observer.progress(index, len(pts))
    except BaseException:
        proc.kill()
        raise
    finally:
        proc.stdout.close()
        code = proc.wait()
        reader.join()
        proc.stderr.close()
    if code != 0:
        stderr = b"".join(errors).decode("utf-8", "replace")
        raise SyncError(f"ffmpeg failed while reading {video}: {stderr.strip()[-500:]}")
    if index != len(pts):
        raise SyncError(f"Decoded {index} frame(s) for {len(pts)} timestamp(s). The video cannot be used.")
    observer.check()
    observer.progress(index, len(pts))
    return np.array(rows, dtype=float).reshape(-1, 5)


# ---------------------------------------------------------------------------------------------- correlations
def _image_rates(flow: np.ndarray):
    t0, t1, dx, dy, ang = flow.T
    ok = _usable(t0, t1, flow)
    if ok.sum() <= 100:
        raise SyncError("Too few usable frames to synchronize the video.")
    img = _axis_rates(dx[ok], dy[ok], ang[ok], (t1 - t0)[ok])
    return t0[ok], t1[ok], img


class _Logs:
    def __init__(self, flights: list[Flight]):
        # Each power cycle has sorted, non-overlapping logs. Restart the integral at each arming.
        self.flights = flights
        self.starts = np.array([f.start for f in flights])
        self.ends = np.array([f.end for f in flights])
        self.t = np.concatenate([f.t for f in flights])
        integrals = []
        for f in flights:
            dt = np.diff(f.t)
            cums = [np.concatenate([[0.0], np.cumsum((g[1:] + g[:-1]) / 2 * dt)]) for g in f.gyro.T]
            integrals.append(cums)
        self.cums = np.concatenate(integrals, axis=1)

    def overlap(self, clock: ClockModel, start: float, end: float) -> tuple[float, float]:
        """Video time from the first to the last log visible in this clip."""
        visible = (self.ends > clock.to_fc(start)) & (self.starts < clock.to_fc(end))
        if not visible.any():
            raise SyncError("The video does not overlap any blackbox logs.")
        return max(start, clock.to_video(self.starts[visible][0])), min(end, clock.to_video(self.ends[visible][-1]))

    def rates(self, a, b):
        """Mean gyro rate of each axis over the frame intervals [a, b] in FC time."""
        for integral in self.cums:
            yield (np.interp(b, self.t, integral) - np.interp(a, self.t, integral)) / (b - a)

    def scores(self, a, b, img, flight: Flight | None = None):
        """Sum |Pearson r| over axes for frame intervals [a, b] in FC time.

        For refinement, score one clock across all logs. For verification, each row is a shift
        of the same window. Recompute the means over just the pairs covered at that shift.
        """
        if flight is None:
            # A pair is inside one log if more logs started before a than ended by b.
            inside = np.searchsorted(self.starts, a) > np.searchsorted(self.ends, b, side="right")
        else:
            inside = (a > flight.start) & (b < flight.end)
        n = inside.sum(axis=-1)

        def centered(x):
            mean = (x * inside).sum(axis=-1, keepdims=True) / np.maximum(n[..., None], 1)
            return (x - mean) * inside

        total = 0.0
        for rate, image in zip(self.rates(a, b), img):
            x, y = centered(rate), centered(image)
            norm = np.sqrt((x * x).sum(axis=-1) * (y * y).sum(axis=-1))
            with np.errstate(invalid="ignore", divide="ignore"):
                total += np.abs((x * y).sum(axis=-1) / norm)
        return np.where((n >= MIN_PAIRS) & np.isfinite(total), total, np.nan)


class _Spectra:
    """Cache Fourier transforms of the fixed gyro series by transform size."""

    def __init__(self, gyro: list[np.ndarray], mask: np.ndarray):
        self.gyro, self.mask = gyro, mask
        self.cache: dict[int, tuple] = {}

    def get(self, size: int):
        if size not in self.cache:
            rf = np.fft.rfft
            self.cache[size] = (rf(self.mask, size), [(rf(y, size), rf(y * y, size)) for y in self.gyro])
        return self.cache[size]


def _pearson_all_lags(xs: list[np.ndarray], mx: np.ndarray, spectra: _Spectra, n_min: float):
    """Use FFT to sum the absolute Pearson correlations across axes for xs[k] (video) and the gyro at each lag.

    The correlation is c[L] = sum_i u[i] * v[i + L] for L from -(nx - 1) to ny - 1.
    Return (score[lag], overlapping bins[lag], lags)."""
    nx, ny = len(mx), len(spectra.mask)
    size = 1 << int(np.ceil(np.log2(nx + ny)))
    f_my, f_gyro = spectra.get(size)

    def xcorr(fu, fv):
        c = np.fft.irfft(np.conj(fu) * fv, size)
        return np.concatenate([c[size - (nx - 1):], c[:ny]]) if nx > 1 else c[:ny]

    f_mx = np.fft.rfft(mx, size)
    n = np.rint(xcorr(f_mx, f_my))
    total = np.zeros(nx + ny - 1)
    for x, (f_y, f_yy) in zip(xs, f_gyro):
        f_x = np.fft.rfft(x, size)
        sx, sy = xcorr(f_x, f_my), xcorr(f_mx, f_y)
        sxx, syy, sxy = xcorr(np.fft.rfft(x * x, size), f_my), xcorr(f_mx, f_yy), xcorr(f_x, f_y)
        with np.errstate(invalid="ignore", divide="ignore"):
            r = (sxy - sx * sy / n) / np.sqrt((sxx - sx * sx / n) * (syy - sy * sy / n))
        r[(n < n_min) | ~np.isfinite(r)] = 0.0
        total += np.abs(r)
    return total, n, np.arange(-(nx - 1), ny)


def _bin_mean(times, values, start, nbins):
    idx = np.floor((times - start) / BIN).astype(np.int64)
    keep = (idx >= 0) & (idx < nbins)
    s = np.bincount(idx[keep], values[keep], nbins)
    c = np.bincount(idx[keep], None, nbins)
    with np.errstate(invalid="ignore"):
        mean = np.where(c > 0, s / np.maximum(c, 1), 0.0)
    return mean, (c > 0).astype(float)


def _global_search(t0, t1, img, flights: list[Flight], trace=None, cycle=(1, 1)):
    fc_start, fc_end = flights[0].start, flights[-1].end
    ny = int(np.ceil((fc_end - fc_start) / BIN)) + 1
    t = np.concatenate([f.t for f in flights])
    gyro = []
    for k in range(3):
        mean, mask = _bin_mean(t, np.concatenate([f.gyro[:, k] for f in flights]), fc_start, ny)
        gyro.append(mean * mask)
    spectra = _Spectra(gyro, mask)
    n_min = MIN_OVERLAP_S / BIN * 0.5
    results = []  # (score[lag], overlapping bins[lag], offsets, drift)
    for drift in DRIFTS:
        centre = (t0 + t1) / 2 * (1 + drift)
        c0 = centre.min()
        nx = int(np.ceil((centre.max() - c0) / BIN)) + 1
        binned = [_bin_mean(centre, axis, c0, nx) for axis in img]
        mx = binned[0][1]
        score, n, lags = _pearson_all_lags([mean * mx for mean, _ in binned], mx, spectra, n_min)
        results.append((score, n, fc_start + lags * BIN - c0, drift))
    peaks = [(int(np.argmax(s)), s, n, o, d) for s, n, o, d in results]
    score, offset, drift, overlap = max((float(s[i]), float(o[i]), d, float(n[i])) for i, s, n, o, d in peaks)
    if score <= 0:
        raise SyncError("Too little overlapping motion to synchronize the video and blackbox logs.")

    # Compare at the start of the video. A comparison at timestamp zero can mistake a
    # neighbouring drift rate for a rival if the timestamps start far from zero.
    # The correlation of unrelated motion grows as 1/sqrt(n) when the overlap n shrinks, so a few
    # seconds at the edge of the logs can score high by chance. Discount a rival that rests on less
    # overlap than the winner. Never boost one with more: a short winner gets no advantage.
    rival, runner_up = 0.0, None
    for s, n, o, d in results:
        far = np.abs(o - offset + (d - drift) * t0[0]) > 1.0
        if far.any():
            weight = np.sqrt(np.clip(n[far] / overlap, 0, 1))
            weighted = s[far] * weight
            top = float(weighted.max())
            if top > rival:
                rival, runner_up = top, (float(o[far][np.argmax(weighted)]), float(d))
    ratio = score / rival if rival > 0 else float("inf")
    if trace:
        edges = np.linspace(min(o[0] for _, _, o, _ in results), max(o[-1] for _, _, o, _ in results),
                            TRACE_COLUMNS + 1)
        heat = np.zeros((len(results), TRACE_COLUMNS), np.float32)
        for row, (s, _, o, _) in zip(heat, results):
            # The maximum, not the mean: a peak is narrower than a column.
            np.maximum.at(row, np.clip(np.searchsorted(edges, o, side="right") - 1, 0, TRACE_COLUMNS - 1), s)
        trace(SearchTrace(*cycle, heat, edges, DRIFTS.copy(), (offset, float(drift), score), runner_up,
                          ratio, MIN_PEAK_RATIO))
    return ClockModel(drift, offset), ratio


def _refine(logs: _Logs, t0, t1, img, seed: ClockModel, history: list | None = None) -> ClockModel:
    """Search jointly for corrections in ms at the two ends of the overlap.

    When most motion is near one end, changing drift alone can spoil the alignment there.
    Moving the opposite endpoint leaves that motion aligned. Both axes have the same resolution
    in time regardless of video length.
    """
    start, end = logs.overlap(seed, t0[0], t1[-1])

    def clock(left, right):
        change = (right - left) / 1000 / (end - start)
        return ClockModel(seed.drift + change, seed.offset + left / 1000 - change * start)

    @cache
    def score(left, right):
        candidate = clock(left, right)
        # A short overlap can give a good offset but a poor coarse drift estimate.
        if abs(candidate.drift) > MAX_DRIFT:
            return -1.0
        s = float(logs.scores(candidate.to_fc(t0), candidate.to_fc(t1), img))
        return s if np.isfinite(s) else -1.0

    def keep():
        if history is not None and best >= 0:
            candidate = clock(left, right)
            history.append((candidate.offset, candidate.drift, best))

    left = right = 0
    best = score(left, right)
    keep()
    for step in (20, 8, 4, 2, 1, 0.5):
        # Re-centre a small grid until stationary. Bound the work even on a noisy slope.
        for _ in range(6):
            x, y = left, right
            for i, j in product(range(-2, 3), repeat=2):
                a, b = x + i * step, y + j * step
                s = score(a, b)
                if s > best:
                    best, left, right = s, a, b
                    keep()
            if (left, right) == (x, y):
                break
    if best < 0:
        raise SyncError("Too few correlated frame pairs to refine synchronization.")
    return clock(left, right)


def _windows(logs: _Logs, t0, t1, clock: ClockModel):
    """Yield each flight with the mask of the frame pairs of one of its sliding windows."""
    for f in logs.flights:
        ws = max(t0[0], clock.to_video(f.start))
        end = min(t1[-1], clock.to_video(f.end))
        while ws + WINDOW * 0.6 <= end:
            # A partial final window must not borrow motion from the next arming.
            win = (t0 >= ws) & (t1 <= min(ws + WINDOW, end))
            ws += WINDOW_STEP
            if win.sum() >= MIN_PAIRS:
                yield f, win


def _trace_window(logs: _Logs, t0, t1, img, clock: ClockModel, history: list, cycle) -> RefineTrace | None:
    """Show the refinement on the 10 s window that the final clock explains best."""
    a, b = clock.to_fc(t0), clock.to_fc(t1)
    best = None
    for f, win in _windows(logs, t0, t1, clock):
        score = float(logs.scores(a[win], b[win], img[:, win], f))
        if np.isfinite(score) and (best is None or score > best[0]):
            best = score, win
    if best is None:
        return None
    win = best[1]
    gyro = np.array(list(logs.rates(a[win], b[win])))
    return RefineTrace(*cycle, np.array(history), float(t0[win][0]), float(t1[win][-1]), (t0[win] + t1[win]) / 2,
                       img[:, win].copy(), gyro)


def _check_residuals(residuals: np.ndarray) -> tuple[float, float, float, int]:
    """Compare windows to the model. Drop outliers, then check thresholds on the remaining windows.

    Return the mean residual, standard deviation, maximum residual, and number of windows dropped.

    A window agrees when it lies within MAX_RESIDUAL of the model itself, not of the median residual: with the
    median as reference, a window 50 ms from a +2 ms median passed the filter, then failed the max check (52 ms)
    and rejected a flight whose 39 other windows agreed within 24 ms. The kept windows therefore always meet
    MAX_RESIDUAL; MIN_AGREEING, MAX_BIAS and MAX_RESIDUAL_STD still reject a sync that does not fit."""
    agreeing = np.abs(residuals) <= MAX_RESIDUAL
    if agreeing.sum() < MIN_WINDOWS or agreeing.mean() < MIN_AGREEING:
        raise SyncError(
            f"Inconsistent synchronization. Only {int(agreeing.sum())} of {len(residuals)} 10-second window(s) "
            "agree. The video and blackbox logs do not appear to match.")
    # The same evidence that confirms a clock can contradict it. Consecutive windows
    # that agree on a different offset can indicate a time jump, even near the end.
    for i in np.flatnonzero(~agreeing):
        run = residuals[i:i + MIN_WINDOWS]
        if len(run) == MIN_WINDOWS and not agreeing[i:i + MIN_WINDOWS].any() and run.std() <= MAX_RESIDUAL_STD:
            raise SyncError("Inconsistent synchronization. Consecutive windows indicate a change in timing.")
    kept = residuals[agreeing]
    bias, std, worst = float(kept.mean()), float(kept.std()), float(np.abs(kept).max())
    if abs(bias) > MAX_BIAS or std > MAX_RESIDUAL_STD:
        raise SyncError(
            f"Inconsistent synchronization (mean residual {bias * 1e3:+.0f} ms, standard deviation {std * 1e3:.0f} ms, max "
            f"{worst * 1e3:.0f} ms). The video and blackbox logs do not appear to match.")
    return bias, std, worst, int((~agreeing).sum())


def _smooth_shift(local: np.ndarray, distant: np.ndarray) -> float | None:
    """Best shift of a window whose motion is too smooth for the local sharpness test, or None.

    Smooth motion gives a broad local peak, so the local median is high and a genuine peak looks flat.
    Compare it instead with the median over a uniform 10 ms grid across ±1 s. The peak is the larger of the
    near and distant peaks, so a distant winner stays in the result as a contradicting residual."""
    grid = np.r_[local[::5], distant]  # WINDOW_SHIFTS has a 2 ms step and DISTANT_SHIFTS a 10 ms step.
    if not np.isfinite(grid).any():
        # Without a finite score on the grid, a peak between grid points would pass the absolute test alone.
        return None
    scores = np.r_[local, distant]
    if np.nanmax(scores) > max(MIN_WINDOW_SCORE, MIN_WINDOW_SHARPNESS * np.nanmedian(grid)):
        return float(ALL_SHIFTS[np.nanargmax(scores)])
    return None


def _smooth_flight_verified(primary: list, windows: list, min_span: float) -> bool:
    """Decide whether the alternate windows may join exactly two sharp windows.

    Two sharp windows must be disjoint, agree with the clock and span at least `min_span` seconds.
    A timing jump between two pristine anchors is only visible in the windows between them, so the extra
    evidence must start and end on an agreeing window and include at least MIN_WINDOWS disjoint agreeing windows.
    Windows are (start, end, shift) triples, and `windows` is sorted."""
    (start, end, first), (start2, end2, second) = primary
    if end > start2 or max(abs(first), abs(second)) > MAX_RESIDUAL:
        return False
    if end2 - start < min_span:
        return False
    if abs(windows[0][2]) > MAX_RESIDUAL or abs(windows[-1][2]) > MAX_RESIDUAL:
        return False
    disjoint, last_end = 0, -np.inf
    for ws, we, shift in windows:
        if abs(shift) <= MAX_RESIDUAL and ws >= last_end:
            disjoint, last_end = disjoint + 1, we
    return disjoint >= MIN_WINDOWS


def _window_residuals(logs: _Logs, t0, t1, img, clock: ClockModel, min_span: float, report: list | None = None):
    """Measure local time errors without using the verification windows to fit the clock.

    `min_span` (s) is the least video time that two sharp windows must span before smooth windows can join them.
    `report` receives (start, end, residual or NaN, local scores) for every scored window, even on failure."""
    primary = []  # (start, end, shift) of windows with a sharp peak, in chronological order
    extra = []  # (start, end, shift) of smooth windows that pass only the wider comparison
    a, b = clock.to_fc(t0), clock.to_fc(t1)
    for f, win in _windows(logs, t0, t1, clock):
        # Keep the fitted drift within each window. Using a constant offset can introduce
        # up to 25 ms of error at the edges of a 10 s window at 5 ms/s.
        def score(shifts):
            return logs.scores(a[win] + shifts[:, None], b[win] + shifts[:, None], img[:, win], f)

        local = score(WINDOW_SHIFTS)
        if not np.isfinite(local).any():
            continue
        span = (t0[win][0], t1[win][-1])
        if report is not None:
            report.append((*span, local))
        threshold = max(MIN_WINDOW_SCORE, MIN_WINDOW_SHARPNESS * np.nanmedian(local))
        if np.nanmax(local) > threshold:
            primary.append((*span, WINDOW_SHIFTS[np.nanargmax(local)]))
            continue
        # A jump beyond 300 ms can make an otherwise clear stretch of motion disappear
        # from the local search. These extra peaks can only count against the clock.
        distant = score(DISTANT_SHIFTS)
        if np.any(distant > threshold):
            primary.append((*span, DISTANT_SHIFTS[np.nanargmax(distant)]))
        elif (shift := _smooth_shift(local, distant)) is not None:
            extra.append((*span, shift))
    # Smooth motion can leave only two sharp windows. Other windows count only when those two are verified.
    windows = primary
    if len(primary) == 2:
        combined = sorted(primary + extra)
        if _smooth_flight_verified(primary, combined, min_span):
            windows = combined
    if report is not None:
        counted = {(start, end): shift for start, end, shift in windows}
        report[:] = [(start, end, counted.get((start, end), np.nan), local) for start, end, local in report]
    if len(windows) < MIN_WINDOWS:
        raise SyncError(
            f"Could not verify synchronization. Found {len(windows)} usable 10-second window(s), with {MIN_WINDOWS} "
            "required. There may be too little movement in the flight.")
    return np.array(windows).T


def find_clock(
    flow: np.ndarray, flights: list[Flight], out: Callable[[str], None] = print,
    trace: Callable[[object], None] | None = None, cycle: tuple[int, int] = (1, 1),
) -> ClockModel:
    """`trace` receives the sync_trace items of power cycle `cycle` (number, count) as they are computed."""
    t0, t1, img = _image_rates(flow)
    seed, ratio = _global_search(t0, t1, img, flights, trace, cycle)
    out(f"    Global search: offset {seed.offset:+.2f} s, drift {seed.drift * 1e3:+.1f} ms/s, "
        f"peak score {ratio:.2f}x the runner-up")
    if ratio < MIN_PEAK_RATIO:
        raise SyncError(
            f"Ambiguous synchronization. The best alignment scored only {ratio:.2f} times as high as the runner-up "
            f"(minimum {MIN_PEAK_RATIO}). There may be too little movement in the flight.")

    logs = _Logs(flights)
    history = [] if trace else None
    clock = _refine(logs, t0, t1, img, seed, history)
    if trace and (window := _trace_window(logs, t0, t1, img, clock, history, cycle)):
        trace(window)
    out(f"    Refined offset: {clock.offset:+.3f} s, drift: {clock.drift * 1e3:+.2f} ms/s")

    # Frame pairs rejected for poor flow are still part of the video we will render.
    # A cluster of sharp windows at one end cannot verify drift across the whole overlap.
    start, end = logs.overlap(clock, flow[0, 0], flow[-1, 1])
    min_span = MIN_VERIFIED_SPAN * (end - start)
    report = [] if trace else None
    sd = agreeing = None
    try:
        starts, ends, residuals = _window_residuals(logs, t0, t1, img, clock, min_span, report)
        bias, std, worst, outliers = _check_residuals(residuals)
        kept = np.abs(residuals) <= MAX_RESIDUAL
        if ends[kept].max() - starts[kept].min() < min_span:
            raise SyncError("Could not verify clock drift. Matching windows cover too little of the flight.")
        sd, agreeing = std, len(residuals) - outliers
    finally:
        # A rejected clock is shown with the windows that rejected it.
        if report:
            trace(VerifyTrace(*cycle, np.array([window[:3] for window in report]), WINDOW_SHIFTS.copy(),
                              np.array([window[3] for window in report], np.float32), MAX_RESIDUAL, float(t1[-1]),
                              sd, agreeing))
    out(f"    {len(residuals) - outliers} matching 10-second window(s)"
        + (f" ({outliers} outlier(s) dropped)" if outliers else "")
        + f", mean residual {bias * 1e3:+.1f} ms, standard deviation {std * 1e3:.1f} ms, max {worst * 1e3:.1f} ms")
    return clock


def synchronize(
    flow: np.ndarray, cycles: list[list[Flight]], observer: JobObserver = JobObserver()
) -> tuple[list[Flight], ClockModel]:
    """Return all armings on one timeline for both the overlay and chapters.

    Search the full recording independently for every power cycle. Restricting the
    next search to the remaining video could hide a rival or a conflict in flash order.
    The logs can start before the recording and continue after it stops. Leave out a cycle only when
    flash order and the verified clock of another cycle prove that none of its armings can be in the video.
    """
    observer.check()
    trace = observer.sync if observer.wants_sync else None
    if len(cycles) == 1:
        flights = cycles[0]
        clock = find_clock(flow, flights, observer.message, trace)
        start_note = "after" if clock.offset > 0 else "before"
        observer.message(f"    Video started {abs(clock.to_video(0.0)):.2f} s {start_note} the drone powered on, "
            f"clock drift {clock.drift * 1e3:+.2f} ms/s")
        return flights, clock

    aligned = []
    failure = None  # error of the first cycle without a match, until a later cycle proves that it came before the video
    held = []  # trace items after that error. If it stands, the last scene shown must be the one that failed.
    for i, cycle in enumerate(cycles, 1):
        observer.check()
        label = f"Power cycle {i}/{len(cycles)}"
        if aligned:
            # The drone cannot power on before the previous disarm. The fastest allowed clock gives the
            # earliest possible arming. Every later cycle starts after this one, so none can be visible.
            earliest = aligned[-1].end + cycle[0].start / (1 + MAX_DRIFT)
            if earliest >= flow[-1, 1]:
                observer.message(f"    {label}: skipped with any later cycle. It cannot arm before {earliest:.2f} s, "
                                 f"and the video ends at {flow[-1, 1]:.2f} s.")
                break
        observer.message(f"    {label} ({len(cycle)} arming(s))")
        try:
            clock = find_clock(flow, cycle, observer.message, held.append if trace and failure else trace,
                               (i, len(cycles)))
        except SyncError as exc:
            error = SyncError(f"{label}: {exc}")
            if aligned:
                raise error from exc
            observer.message(f"    {error}")
            failure = failure or error
            continue

        # Time zero on the new clock must come after the previous disarm,
        # even when the armings themselves do not overlap.
        boot = clock.to_video(0.0)
        if aligned and boot <= aligned[-1].end:
            raise SyncError(f"{label}: power-on at {boot:.2f} s conflicts with the previous cycle "
                            f"ending at {aligned[-1].end:.2f} s.")
        mapped = [replace(f, t=clock.to_video(f.t)) for f in cycle]
        if mapped[0].end <= flow[0, 0] or mapped[-1].start >= flow[-1, 1]:
            raise SyncError(f"{label}: some armings fall outside the recording.")
        if failure:
            # Every earlier cycle ended before this power-on. The fastest allowed clock gives the latest one.
            latest = mapped[0].start - cycle[0].start / (1 + MAX_DRIFT)
            if latest > flow[0, 0]:
                raise failure
            observer.message(f"    Earlier power cycles skipped. They ended before {latest:+.2f} s, "
                             "before the video starts.")
            for item in held:
                trace(item)
            failure = None
        observer.message(f"    Power-on at {boot:+.2f} s, armings from {mapped[0].start:.2f} to {mapped[-1].end:.2f} s")
        aligned.extend(mapped)
    if failure:
        raise failure
    # Only the timestamps were transformed. No samples are generated in the gaps.
    return aligned, ClockModel(0.0, 0.0)
