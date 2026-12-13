"""Automatically synchronize video with blackbox logs.

Compare image motion (optical flow between consecutive frames) with readings from the drone's gyroscope.
Yaw corresponds to horizontal translation, pitch to vertical translation, and roll to image rotation.
Find the clock model t_fc = (1 + drift) * t_video + offset that maximizes correlation.

1. Search all possible offsets globally with no initial guess, using FFT-based Pearson correlation.
2. Refine the offset and drift using the exact correlation.
3. Verify with sliding 10-second windows, rejecting outliers and checking confidence.
If any step fails, raise an error to avoid producing a video with unreliable synchronization.
"""
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .errors import FpvError
from .flightdata import Flight
from .media import run_ffprobe

FLOW_W, FLOW_H = 360, 288
MAX_PAIR_GAP = 0.12            # maximum gap between consecutive frames (s)
BIN = 0.02                     # global search step (s)
DRIFTS = np.arange(-0.005, 0.00501, 0.0005)  # tested drift rates (s/s), spanning ±5 ms/s
MIN_OVERLAP_S = 20.0           # minimum overlap between video and logs for correlation (s)
MIN_PEAK_RATIO = 1.3           # best peak divided by the best competing peak more than 1 s away
WINDOW = 10.0
WINDOW_STEP = 5.0
MIN_WINDOW_SCORE = 1.5         # sum of |r| across the three axes within a window
MIN_WINDOW_SHARPNESS = 1.8     # peak score divided by the surrounding median score
MIN_WINDOWS = 3
MAX_RESIDUAL_STD = 0.020       # s
MAX_RESIDUAL = 0.050           # s
MAX_BIAS = 0.015               # s
MIN_AGREEING = 0.8             # minimum fraction of windows within MAX_RESIDUAL of the median


class SyncError(FpvError):
    """Synchronization between video and blackbox logs failed or is unreliable."""


@dataclass
class ClockModel:
    drift: float      # s/s
    offset: float     # s

    def to_fc(self, v: np.ndarray | float) -> np.ndarray | float:
        return v * (1 + self.drift) + self.offset


# ---------------------------------------------------------------------------------------------- optical flow
def video_frame_times(ffprobe: Path, video: Path) -> np.ndarray:
    """Presentation timestamps (s) for frames actually present.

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
    if len(pts) < 2 or np.any(np.diff(pts) <= 0):
        raise SyncError(f"Cannot read frame timestamps for {video}.")
    return pts


def compute_flow(
    ffmpeg: Path, video: Path, pts: np.ndarray, progress: Callable[[int, int], None] | None = None
) -> np.ndarray:
    """Motion between consecutive frames, with columns t0, t1, dx (px), dy (px), and angle (°)."""
    command = [str(ffmpeg), "-nostdin", "-v", "error", "-i", str(video), "-map", "0:v:0", "-fps_mode", "passthrough",
               "-vf", f"scale={FLOW_W}:{FLOW_H},format=gray", "-f", "rawvideo", "-"]
    mask = np.full((FLOW_H, FLOW_W), 255, np.uint8)
    mask[int(FLOW_H * 0.72):, :] = 0   # bottom OSD block
    mask[:int(FLOW_H * 0.08), :] = 0   # top strip
    centre = np.array([FLOW_W / 2, FLOW_H / 2])
    size = FLOW_W * FLOW_H
    rows = []
    prev = None
    index = 0
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            img = np.frombuffer(buf, np.uint8).reshape(FLOW_H, FLOW_W)
            if prev is not None and index < len(pts):
                dx = dy = ang = np.nan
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
            prev = img
            index += 1
            if progress is not None and index % 30 == 0:
                progress(index, len(pts))
    finally:
        proc.stdout.close()
        stderr = proc.stderr.read().decode("utf-8", "replace")
        proc.stderr.close()
        code = proc.wait()
    if code != 0:
        raise SyncError(f"ffmpeg failed while reading {video}: {stderr.strip()[-500:]}")
    if index != len(pts):
        raise SyncError(f"Decoded {index} frame(s) for {len(pts)} timestamp(s). The video cannot be used.")
    if progress is not None:
        progress(index, len(pts))
    return np.array(rows, dtype=float).reshape(-1, 5)


# ---------------------------------------------------------------------------------------------- correlations
def _image_rates(flow: np.ndarray):
    t0, t1, dx, dy, ang = flow.T
    dt = t1 - t0
    ok = np.isfinite(dx) & (dt < MAX_PAIR_GAP)
    # Gyro axis k (0 roll, 1 pitch, 2 yaw) and its corresponding image motion
    img = [np.where(ok, ang, 0) / dt, np.where(ok, dy, 0) / dt, np.where(ok, dx, 0) / dt]
    return t0, t1, ok, img


class _Logs:
    def __init__(self, flights: list[Flight]):
        self.items = []
        for f in flights:
            cums = [np.concatenate([[0.0], np.cumsum((g[1:] + g[:-1]) / 2 * np.diff(f.t))]) for g in f.gyro.T]
            self.items.append((f.t, cums))
        self.start = min(f.start for f in flights)
        self.end = max(f.end for f in flights)

    def scores(self, t0, t1, ok, img, offset, drift):
        """Sum |r| across the three axes for image motion and gyro readings averaged over each frame interval."""
        a = t0 * (1 + drift) + offset
        b = t1 * (1 + drift) + offset
        g = [[], [], []]
        im = [[], [], []]
        for tg, cums in self.items:
            sel = ok & (a > tg[0]) & (b < tg[-1])
            if not sel.any():
                continue
            for k in range(3):
                g[k].append((np.interp(b[sel], tg, cums[k]) - np.interp(a[sel], tg, cums[k])) / (b[sel] - a[sel]))
                im[k].append(img[k][sel])
        n = sum(len(x) for x in g[0])
        if n < 40:
            return None, n
        total = 0.0
        for k in range(3):
            x, y = np.concatenate(g[k]), np.concatenate(im[k])
            if x.std() == 0 or y.std() == 0:
                return None, n
            total += abs(float(np.corrcoef(x, y)[0, 1]))
        return total, n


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

    The correlation is c[L] = sum_i u[i] * v[i + L] for L from -(nx - 1) to ny - 1. Return (score[lag], lags)."""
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
    return total, np.arange(-(nx - 1), ny)


def _bin_mean(times, values, start, nbins):
    idx = np.floor((times - start) / BIN).astype(np.int64)
    keep = (idx >= 0) & (idx < nbins)
    s = np.bincount(idx[keep], values[keep], nbins)
    c = np.bincount(idx[keep], None, nbins)
    with np.errstate(invalid="ignore"):
        mean = np.where(c > 0, s / np.maximum(c, 1), 0.0)
    return mean, (c > 0).astype(float)


def _global_search(t0, t1, ok, img, flights: list[Flight], fc_start: float, fc_end: float):
    ny = int(np.ceil((fc_end - fc_start) / BIN)) + 1
    t = np.concatenate([f.t for f in flights])
    gyro = []
    for k in range(3):
        mean, mask = _bin_mean(t, np.concatenate([f.gyro[:, k] for f in flights]), fc_start, ny)
        gyro.append(mean * mask)
    spectra = _Spectra(gyro, mask)
    n_min = MIN_OVERLAP_S / BIN * 0.5
    results = []  # (score[lag], offsets, drift)
    for drift in DRIFTS:
        centre = (t0[ok] + t1[ok]) / 2 * (1 + drift)
        c0 = centre.min()
        nx = int(np.ceil((centre.max() - c0) / BIN)) + 1
        binned = [_bin_mean(centre, img[k][ok], c0, nx) for k in range(3)]
        mx = binned[0][1]
        score, lags = _pearson_all_lags([mean * mx for mean, _ in binned], mx, spectra, n_min)
        results.append((score, fc_start + lags * BIN - c0, drift))
    best = max(((float(s.max()), float(o[int(np.argmax(s))]), d) for s, o, d in results))
    # The runner-up is the highest score more than 1 s from the selected peak across all drift rates
    rival = 0.0
    for s, o, _ in results:
        far = np.abs(o - best[1]) > 1.0
        if far.any():
            rival = max(rival, float(s[far].max()))
    return best, rival


def _refine(logs: _Logs, t0, t1, ok, img, offset, drift, v_mid):
    """Use coordinate descent on offset at the video midpoint and drift, two weakly correlated parameters."""
    mid = offset + drift * v_mid  # local offset at the midpoint of the overlap

    def score(m, d):
        s, _ = logs.scores(t0, t1, ok, img, m - d * v_mid, d)
        return -1.0 if s is None else s

    best = score(mid, drift)
    for span, step, dspan, dstep in ((0.1, 0.004, 0.001, 0.0001), (0.02, 0.001, 0.0002, 0.00002),
                                     (0.004, 0.0005, 0.00004, 0.00001)):
        for _ in range(2):
            for m in np.arange(mid - span, mid + span + step / 2, step):
                s = score(float(m), drift)
                if s > best:
                    best, mid = s, float(m)
            for d in np.arange(drift - dspan, drift + dspan + dstep / 2, dstep):
                s = score(mid, float(d))
                if s > best:
                    best, drift = s, float(d)
    return best, mid - drift * v_mid, drift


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
    kept = residuals[agreeing]
    bias, std, worst = float(kept.mean()), float(kept.std()), float(np.abs(kept).max())
    if abs(bias) > MAX_BIAS or std > MAX_RESIDUAL_STD:
        raise SyncError(
            f"Inconsistent synchronization (mean residual {bias * 1e3:+.0f} ms, standard deviation {std * 1e3:.0f} ms, max "
            f"{worst * 1e3:.0f} ms). The video and blackbox logs do not appear to match.")
    return bias, std, worst, int((~agreeing).sum())


def find_clock(flow: np.ndarray, flights: list[Flight], out: Callable[[str], None] = print) -> ClockModel:
    if not np.isfinite(flow[:, 2]).sum() > 100:
        raise SyncError("Too few usable frames to synchronize the video.")
    t0, t1, ok, img = _image_rates(flow)
    logs = _Logs(flights)

    (score, offset, drift), rival = _global_search(t0, t1, ok, img, flights, logs.start, logs.end)
    ratio = score / rival if rival > 0 else float("inf")
    out(f"    Global search: offset {offset:+.2f} s, drift {drift * 1e3:+.1f} ms/s, "
        f"peak score {ratio:.2f}x the runner-up")
    if score <= 0 or ratio < MIN_PEAK_RATIO:
        raise SyncError(
            f"Ambiguous synchronization. The best alignment scored only {ratio:.2f} times as high as the runner-up "
            f"(minimum {MIN_PEAK_RATIO}). There may be too little movement in the flight.")

    covered = ok & (t0 * (1 + drift) + offset > logs.start) & (t1 * (1 + drift) + offset < logs.end)
    v_mid = float(np.median(t0[covered])) if covered.any() else float(np.median(t0))
    _, offset, drift = _refine(logs, t0, t1, ok, img, offset, drift, v_mid)
    out(f"    Refined offset: {offset:+.3f} s, drift: {drift * 1e3:+.2f} ms/s")

    # Verify with sliding windows
    points = []
    for f in flights:
        v_start = (f.start - offset) / (1 + drift)
        v_end = (f.end - offset) / (1 + drift)
        ws = v_start
        while ws + WINDOW * 0.6 <= v_end:
            we = ws + WINDOW
            mid = (ws + we) / 2
            predicted = mid * drift + offset
            grid = np.arange(predicted - 0.3, predicted + 0.3001, 0.002)
            win = (t0 >= ws) & (t1 <= we)
            w_t0, w_t1, w_ok, w_img = t0[win], t1[win], ok[win], [x[win] for x in img]
            scores = []
            for o in grid:
                # Use a constant local offset within the window, t_fc = t + o
                s, _ = logs.scores(w_t0, w_t1, w_ok, w_img, o, 0.0)
                scores.append(np.nan if s is None else s)
            scores = np.array(scores)
            if np.isfinite(scores).any():
                i = int(np.nanargmax(scores))
                sharp = scores[i] / np.nanmedian(scores)
                if scores[i] > MIN_WINDOW_SCORE and sharp > MIN_WINDOW_SHARPNESS:
                    points.append((mid, float(grid[i])))
            ws += WINDOW_STEP
    if len(points) < MIN_WINDOWS:
        raise SyncError(
            f"Could not verify synchronization. Found {len(points)} usable 10-second window(s), with {MIN_WINDOWS} "
            "required. There may be too little movement in the flight.")
    p = np.array(points)
    # Check each window against the model fitted to all frames. An isolated window may pick up a spurious
    # peak (little movement or the edge of a log), so drop it if the vast majority agree.
    residuals = p[:, 1] - (drift * p[:, 0] + offset)
    bias, std, worst, outliers = _check_residuals(residuals)
    out(f"    {len(points) - outliers} matching 10-second window(s)"
        + (f" ({outliers} outlier(s) dropped)" if outliers else "")
        + f", mean residual {bias * 1e3:+.1f} ms, standard deviation {std * 1e3:.1f} ms, max {worst * 1e3:.1f} ms")
    return ClockModel(drift=drift, offset=offset)
