"""The traced sync computes the same numbers as the untraced one, and the trace describes them."""
import numpy as np
import pytest
from test_flight_sync import make_flight, make_flow

from fpv_uploader.console import JobObserver
from fpv_uploader.sync import MAX_RESIDUAL, SAMPLE_FRAMES, SyncError, compute_flow, synchronize, video_frame_times
from fpv_uploader.sync_trace import FlowSample, RefineTrace, SearchTrace, VerifyTrace


class Collect(JobObserver):
    wants_sync = True

    def __init__(self):
        self.items, self.messages = [], []
        self.sync, self.message = self.items.append, self.messages.append


class Refuse(JobObserver):
    def sync(self, item):
        raise AssertionError("An item was built for an observer that does not show the sync.")


def one_flight(seed=42):
    rng = np.random.default_rng(seed)
    flight = make_flight(12.3, 70, rng)
    return flight, make_flow([flight], 0.0019, 12.3, 60, rng)


def test_the_clock_is_identical_and_the_traces_describe_it() -> None:
    flight, flow = one_flight()
    observer = Collect()
    _, traced = synchronize(flow, [[flight]], observer)
    _, plain = synchronize(flow, [[flight]], Refuse())
    assert (traced.offset, traced.drift) == (plain.offset, plain.drift)

    search, refine, verify = observer.items
    assert [type(item) for item in observer.items] == [SearchTrace, RefineTrace, VerifyTrace]
    assert search.winner[0] == pytest.approx(traced.offset, abs=0.1)
    assert search.ratio >= search.min_ratio and abs(search.rival[0] - search.winner[0]) > 0.5
    assert search.heat.max() == pytest.approx(max(search.winner[2], search.heat.max()))
    assert tuple(refine.candidates[-1][:2]) == (traced.offset, traced.drift)
    assert np.all(np.diff(refine.candidates[:, 2]) > 0)
    assert refine.image.shape == refine.gyro.shape == (3, len(refine.times))
    judged = verify.windows[np.isfinite(verify.windows[:, 2]), 2]
    assert verify.agreeing == np.sum(np.abs(judged) <= MAX_RESIDUAL)
    assert any(f"{verify.agreeing} matching 10-second window(s)" in message for message in observer.messages)
    assert verify.scores.shape == (len(verify.windows), len(verify.shifts)) and verify.sd is not None


def test_a_failure_keeps_the_items_sent_before_it() -> None:
    rng = np.random.default_rng(42)
    flight = make_flight(12.3, 164, rng)
    flow = make_flow([flight], 0.00129, 12.3, 160, rng)
    flow[:, :2] += 0.6 * (flow[:, :2] > 90)  # a time jump that only the verification sees
    observer = Collect()
    with pytest.raises(SyncError, match="Inconsistent"):
        synchronize(flow, [[flight]], observer)
    assert [type(item) for item in observer.items] == [SearchTrace, RefineTrace, VerifyTrace]
    assert observer.items[-1].sd is None and len(observer.items[-1].windows) > 3


def test_every_power_cycle_has_its_own_scenes() -> None:
    rng = np.random.default_rng(42)
    cycles = [[make_flight(10, 30, rng)], [make_flight(10, 30, rng)]]
    rows = []
    for cycle, boot, duration in zip(cycles, (-5.5, 45.5), (40, 46)):
        flow = make_flow(cycle, 0.001, 0, duration, rng)
        flow[:, :2] += boot
        rows.append(flow[flow[:, 0] >= 0])
    observer = Collect()
    synchronize(np.vstack(rows), cycles, observer)
    assert [(type(item), item.cycle, item.cycles) for item in observer.items] == [
        (kind, cycle, 2) for cycle in (1, 2) for kind in (SearchTrace, RefineTrace, VerifyTrace)]


def test_an_unmatched_cycle_stays_on_screen_unless_a_later_cycle_rules_it_out() -> None:
    rng = np.random.default_rng(42)
    unmatched, recorded = [make_flight(10, 30, rng)], [make_flight(10, 50, rng)]
    skipped = Collect()
    synchronize(make_flow(recorded, 0.001, 8, 50, rng), [unmatched, recorded], skipped)
    assert [(type(item), item.cycle) for item in skipped.items] == [
        (SearchTrace, 1), (SearchTrace, 2), (RefineTrace, 2), (VerifyTrace, 2)]

    failed = Collect()
    with pytest.raises(SyncError, match="Power cycle 1/2"):
        synchronize(make_flow(recorded, 0.001, -5, 60, rng), [unmatched, recorded], failed)
    assert [(type(item), item.cycle) for item in failed.items] == [(SearchTrace, 1)]


def test_flow_samples_carry_copies_and_leave_the_flow_unchanged(ffmpeg_binaries, sample_video) -> None:
    ffmpeg, ffprobe = ffmpeg_binaries
    pts = video_frame_times(ffprobe, sample_video)
    observer = Collect()
    traced = compute_flow(ffmpeg, sample_video, pts, observer)
    np.testing.assert_array_equal(traced, compute_flow(ffmpeg, sample_video, pts, Refuse()))
    samples = observer.items
    assert all(isinstance(item, FlowSample) for item in samples)
    assert len(samples) == (len(traced) - 1) // SAMPLE_FRAMES + 1
    assert [s.time for s in samples] == list(traced[::SAMPLE_FRAMES, 0])
    assert samples[1].frame.shape == (96, 120) and samples[1].frame.base is None
    assert len(samples[1].p0) == len(samples[1].p1) == len(samples[1].inlier)
    assert samples[1].rates.shape == (3, len(samples[1].times))
