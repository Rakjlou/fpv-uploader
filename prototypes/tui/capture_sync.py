"""Record observations from the production sync so the mock can replay a real flight."""

from argparse import ArgumentParser
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import numpy as np

from fpv_uploader import media, sources, sync
from fpv_uploader.config import Config
from fpv_uploader.flightdata import load_cycles
from model import TRACE_PATH

PHASES = ("flow", "search", "refine", "verify")
FRAME_SIZE = (120, 96)
BURST, BURSTS, CORNERS = 15, 10, 200
SEARCH_COLUMNS = 400


class FlowCapture:
    """Keep short candidate bursts until the clock tells us where the video is armed."""

    def __init__(self, pts):
        self.pts = pts
        self.stride = max(BURST, (len(pts) - 1) // 110)
        self.index = -1
        self.bursts = []

    def run(self, ffmpeg, video):
        cv = sync.cv2
        features, track, affine = cv.goodFeaturesToTrack, cv.calcOpticalFlowPyrLK, cv.estimateAffinePartial2D

        def observe_features(image, *args, **kwargs):
            points = features(image, *args, **kwargs)
            self.index += 1
            self.sample = None
            if self.index % self.stride < BURST:
                if self.index % self.stride == 0:
                    self.bursts.append([])
                    self.mask_bounds = np.flatnonzero(kwargs["mask"][:, 0])[[0, -1]] + (0, 1)
                frame = cv.resize(image, FRAME_SIZE, interpolation=cv.INTER_AREA)
                self.sample = {
                    "index": self.index, "frame": frame,
                    "p0": np.full((CORNERS, 2), np.nan, np.float32),
                    "p1": np.full((CORNERS, 2), np.nan, np.float32),
                    "inlier": np.zeros(CORNERS, bool),
                }
                self.bursts[-1].append(self.sample)
                if points is not None:
                    self.sample["p0"][:len(points)] = points.reshape(-1, 2)
            return points

        def observe_track(*args, **kwargs):
            result = track(*args, **kwargs)
            if self.sample is not None:
                points, status, _ = result
                self.good = np.flatnonzero(status.ravel() == 1)
                self.sample["p1"][self.good] = points.reshape(-1, 2)[self.good]
            return result

        def observe_affine(*args, **kwargs):
            result = affine(*args, **kwargs)
            if self.sample is not None and result[1] is not None:
                self.sample["inlier"][self.good] = result[1].ravel() == 1
            return result

        with patch.multiple(cv, goodFeaturesToTrack=observe_features, calcOpticalFlowPyrLK=observe_track,
                            estimateAffinePartial2D=observe_affine):
            return sync.compute_flow(ffmpeg, video, self.pts)

    def arrays(self, flow, clock, flights):
        complete = [burst for burst in self.bursts if len(burst) == BURST
                    and any(f.start <= clock.to_fc(self.pts[burst[0]["index"]])
                            and clock.to_fc(self.pts[burst[-1]["index"] + 1]) <= f.end for f in flights)]
        if not complete:
            complete = [burst for burst in self.bursts if len(burst) == BURST] or self.bursts

        # Pick active bursts across the whole armed span, instead of clustering at the fastest turn.
        def motion(burst):
            rows = flow[[item["index"] for item in burst], 2:]
            return float(np.nansum(np.abs(rows)))

        frames = [item for group in np.array_split(np.arange(len(complete)), min(BURSTS, len(complete)))
                  for item in max((complete[i] for i in group), key=motion)]
        scale = np.array(FRAME_SIZE, dtype=np.float32) / (sync.FLOW_W, sync.FLOW_H)
        return {
            "frames_gray": np.stack([item["frame"] for item in frames]),
            "frames_p0": np.stack([item["p0"] for item in frames]) * scale,
            "frames_p1": np.stack([item["p1"] for item in frames]) * scale,
            "frames_inlier": np.stack([item["inlier"] for item in frames]),
            "frames_motion": flow[[item["index"] for item in frames]],
            "mask_bounds": self.mask_bounds / sync.FLOW_H,
        }


class ClockCapture:
    """Keep scores and coordinates from each real call so the display needs no sync solver."""

    def __init__(self):
        self.seconds = {}
        self.lags = []
        self.candidates = []
        self.windows = {}
        self.phase = ""
        self.best = -np.inf

    def run(self, flow, cycles):
        pearson, scores = sync._pearson_all_lags, sync._Logs.scores
        search, refine, windows = sync._global_search, sync._refine, sync._window_residuals
        check = sync._check_residuals

        def observe_pearson(*args, **kwargs):
            result = pearson(*args, **kwargs)
            self.lags.append(result)
            return result

        def observe_search(t0, t1, img, flights):
            start = perf_counter()
            result = search(t0, t1, img, flights)
            self.seconds["search"] = perf_counter() - start
            self.seed, self.ratio = result
            self.rates = t0, t1, img
            return result

        def observe_refine(logs, t0, t1, img, seed):
            self.phase = "refine"
            start = perf_counter()
            result = refine(logs, t0, t1, img, seed)
            self.seconds["refine"] = perf_counter() - start
            self.phase = ""
            np.testing.assert_allclose(self.candidates[-1][:2], (result.offset, result.drift), atol=1e-10)
            return result

        def observe_windows(logs, t0, t1, img, clock, min_span):
            self.phase = "verify"
            self.logs, self.clock = logs, clock
            start = perf_counter()
            result = windows(logs, t0, t1, img, clock, min_span)
            self.seconds["verify"] = perf_counter() - start
            self.phase = ""
            self.residuals = result.T
            return result

        def observe_scores(logs, a, b, img, flight=None):
            result = scores(logs, a, b, img, flight)
            if self.phase == "refine":
                score = float(result)
                if np.isfinite(score) and score > self.best:
                    # A cached score cannot become a new best after its first evaluation.
                    t0, t1, _ = self.rates
                    drift = (b[-1] - a[0]) / (t1[-1] - t0[0]) - 1
                    self.best = score
                    self.candidates.append((a[0] - (1 + drift) * t0[0], drift, score))
            elif self.phase == "verify":
                shifts = sync.WINDOW_SHIFTS if len(a) == len(sync.WINDOW_SHIFTS) else sync.DISTANT_SHIFTS
                va, vb = self.clock.to_video(a[0] - shifts[0]), self.clock.to_video(b[0] - shifts[0])
                key = (float(va[0]), float(vb[-1]))
                window = self.windows.setdefault(key, (va, vb, img, flight, []))
                window[-1].append(np.column_stack((shifts, result)))
            return result

        def observe_check(residuals):
            start = perf_counter()
            result = check(residuals)
            self.seconds["verify"] += perf_counter() - start
            self.sd, self.kept = result[1], len(residuals) - result[3]
            return result

        with ExitStack() as stack:
            stack.enter_context(patch.multiple(
                sync, _pearson_all_lags=observe_pearson, _global_search=observe_search,
                _refine=observe_refine, _window_residuals=observe_windows, _check_residuals=observe_check,
            ))
            stack.enter_context(patch.object(sync._Logs, "scores", observe_scores))
            return sync.synchronize(flow, cycles)

    def search_arrays(self, flights):
        t0, t1, _ = self.rates
        offsets = [flights[0].start + lags * sync.BIN - (t0[0] + t1[0]) / 2 * (1 + drift)
                   for (_, _, lags), drift in zip(self.lags, sync.DRIFTS)]
        low, high = min(o[0] for o in offsets), max(o[-1] for o in offsets)
        edges = np.linspace(low, high, SEARCH_COLUMNS + 1)
        heat = np.zeros((len(offsets), SEARCH_COLUMNS), np.float32)
        row = int(np.argmin(np.abs(sync.DRIFTS - self.seed.drift)))
        col = int(np.argmin(np.abs(offsets[row] - self.seed.offset)))
        score, overlap = (float(values[col]) for values in self.lags[row][:2])
        winner = (self.seed.offset, self.seed.drift, score)
        rival_score = 0 if np.isinf(self.ratio) else score / self.ratio
        rival = (np.nan, np.nan, rival_score)
        for i, ((values, count, _), axis, drift) in enumerate(zip(self.lags, offsets, sync.DRIFTS)):
            columns = np.clip(np.searchsorted(edges, axis, side="right") - 1, 0, SEARCH_COLUMNS - 1)
            np.maximum.at(heat[i], columns, values)
            # Locate the peak behind the reported ratio. The algorithm discounts its smaller overlap.
            far = np.abs(axis - winner[0] + (drift - winner[1]) * t0[0]) > 1
            discounted = values * np.sqrt(np.clip(count / overlap, 0, 1))
            matches = np.flatnonzero(far & np.isclose(discounted, rival_score, rtol=1e-12, atol=1e-12))
            if rival_score > 0 and len(matches):
                rival = (axis[matches[0]], drift, rival_score)
        assert np.isinf(self.ratio) or np.isfinite(rival[0])
        return dict(search_heat=heat, search_edges=edges, search_drifts=sync.DRIFTS,
                    winner=winner, rival=rival, ratio=self.ratio, min_ratio=sync.MIN_PEAK_RATIO)

    def window_arrays(self):
        # Scores were sampled in FC time. Match them back to the exact video intervals the verifier returned.
        rows = np.array(list(self.windows))
        residual = np.full(len(rows), np.nan)
        chosen = []
        for start, end, shift in self.residuals:
            index = int(np.argmin(np.abs(rows - (start, end)).sum(axis=1)))
            np.testing.assert_allclose(rows[index], (start, end), atol=1e-9)
            rows[index] = start, end
            residual[index] = shift
            if abs(shift) <= sync.MAX_RESIDUAL:
                chosen.append(index)
        representative = max(chosen, key=lambda i: rows[i, 1] - rows[i, 0])
        original_key = list(self.windows)[representative]
        va, vb, image, flight, curves = self.windows[original_key]

        a, b = self.clock.to_fc(va), self.clock.to_fc(vb)
        gyro = np.array([(np.interp(b, self.logs.t, integral) - np.interp(a, self.logs.t, integral)) / (b - a)
                         for integral in self.logs.cums])
        gyro[:, (a <= flight.start) | (b >= flight.end)] = np.nan

        return dict(verify_windows=np.column_stack((rows, residual, np.abs(residual) <= sync.MAX_RESIDUAL)),
                    verify_limit=sync.MAX_RESIDUAL, window_time=(va + vb) / 2, window_image=image, window_gyro_final=gyro,
                    window_shift_curve=np.concatenate(curves), window_start=rows[representative, 0],
                    window_end=rows[representative, 1])

    def series_arrays(self):
        t0, t1, img = self.rates
        stride = max(1, int(np.ceil(len(t0) / 2200)))
        return dict(image_time=((t0 + t1) / 2)[::stride], image_rates=img[:, ::stride].astype(np.float32))


def capture(folder):
    """Use a single power cycle so its returned clock and search rows describe the same fit."""

    files = sorted(path for path in folder.iterdir() if path.is_file() and not media.is_hidden(path))
    videos = [path for path in files if path.suffix.lower() == ".avi"]
    logs = [path for path in files if path.suffix.lower() in sources.BLACKBOX_EXTENSIONS]
    if len(videos) != 1 or not logs:
        raise SystemExit("Expected one AVI and at least one BBL or BFL file.")
    ffmpeg, ffprobe = media.resolve_binaries(Config())
    video = videos[0]
    cycles = load_cycles(logs)
    print(f"Recording power cycle 1 of {len(cycles)}.", flush=True)
    pts = sync.video_frame_times(ffprobe, video)
    frames = FlowCapture(pts)
    start = perf_counter()
    flow = frames.run(ffmpeg, video)
    flow_seconds = perf_counter() - start
    print(f"Flow {flow_seconds:.3f} s", flush=True)
    observer = ClockCapture()
    flights, clock = observer.run(flow, cycles[:1])
    _, baseline = sync.synchronize(flow, cycles[:1], out=lambda _: None)
    assert baseline == clock, (baseline, clock)
    arrays = frames.arrays(flow, clock, flights) | observer.search_arrays(flights) | observer.window_arrays()
    arrays.update(observer.series_arrays())
    seconds = (flow_seconds, *(observer.seconds[name] for name in PHASES[1:]))
    output = BytesIO()
    np.savez_compressed(output, **arrays, candidates=np.array(observer.candidates),
                        clock=(clock.offset, clock.drift), sd=observer.sd, windows=observer.kept,
                        log_count=len(flights), armed_seconds=sum(f.duration for f in flights),
                        frame_count=len(pts), video_end=pts[-1])
    assert output.tell() < 3_000_000, f"Trace is too large ({output.tell():,} bytes)"
    TRACE_PATH.write_bytes(output.getbuffer())
    for name, elapsed in zip(PHASES, seconds):
        print(f"{name.title():<7} {elapsed:.3f} s")
    print(f"{TRACE_PATH} · {output.tell():,} bytes · {len(arrays['frames_gray'])} sampled frames")


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("flight_dir", type=Path)
    capture(parser.parse_args().flight_dir)
