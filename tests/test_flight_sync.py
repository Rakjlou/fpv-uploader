import hashlib
import math

import numpy as np
import pytest

from fpv_uploader.chapters import build_chapters, format_chapters
from fpv_uploader.console import format_clock
from fpv_uploader.flightdata import Flight, throttle_lookup
from fpv_uploader.overlay import OverlayRenderer
from fpv_uploader.overlay_osd import roll_pitch
from fpv_uploader.sync import ClockModel, SyncError, find_clock

RATE = 800.0


def make_flight(t0: float, duration: float, rng: np.random.Generator) -> Flight:
    t = t0 + np.arange(0, duration, 1 / RATE)
    # Smooth gyro readings from filtered white noise, on the order of a few hundred degrees per second
    raw = rng.normal(size=(len(t), 3))
    kernel = np.hanning(161)
    gyro = np.stack([np.convolve(raw[:, k], kernel / kernel.sum(), "same") for k in range(3)], 1) * 2000
    n = len(t)
    return Flight(
        t=t, gyro=gyro, sticks=np.tile([0.1, 0.5, -0.2, 0.3], (n, 1)), quat=np.zeros((n, 3)),
        motor=np.full((n, 4), 0.4), rpm=np.full((n, 4), 20000.0), rate=np.abs(gyro).max(1),
        gforce=np.ones(n), amps=np.full(n, 3.0), volts=np.linspace(4.1, 3.6, n), dbm=np.full(n, -50.0),
    )


def make_flow(flights: list[Flight], drift: float, offset: float, duration: float, rng: np.random.Generator):
    times = np.arange(0, duration, 1 / 30)
    times = times[rng.random(len(times)) > 0.15]  # missing frames, as with the DVR
    rows = []
    for t0, t1 in zip(times[:-1], times[1:]):
        a, b = t0 * (1 + drift) + offset, t1 * (1 + drift) + offset
        motion = [np.nan] * 3
        for f in flights:
            if f.t[0] < a and b < f.t[-1]:
                sel = (f.t >= a) & (f.t <= b)
                mean = f.gyro[sel].mean(0)
                dt = t1 - t0
                motion = [-0.8 * mean[2] * dt, -0.6 * mean[1] * dt, -0.9 * mean[0] * dt]
                motion = [m + rng.normal(0, 0.15 * abs(m) + 0.3) for m in motion]
                break
        else:
            motion = list(rng.normal(0, 0.5, 3))
        rows.append((t0, t1, motion[0], motion[1], motion[2]))
    return np.array(rows)


@pytest.fixture(scope="module")
def scenario():
    rng = np.random.default_rng(7)
    flights = [make_flight(20, 40, rng), make_flight(75, 30, rng), make_flight(120, 35, rng)]
    return flights, rng


@pytest.mark.parametrize("offset", [12.3, -15.0])
def test_find_clock_recovers_offset_and_drift(scenario, offset: float) -> None:
    flights, rng = scenario
    drift = 0.0019
    flow = make_flow(flights, drift, offset, 160, rng)
    model = find_clock(flow, flights, out=lambda _: None)
    for v in (30.0, 80.0, 130.0):
        assert abs(model.to_fc(v) - (v * (1 + drift) + offset)) < 0.012


def test_find_clock_rejects_unrelated_video(scenario) -> None:
    flights, rng = scenario
    other = [make_flight(f.start, f.duration, np.random.default_rng(99)) for f in flights]
    flow = make_flow(other, 0.0, 5.0, 160, rng)
    with pytest.raises(SyncError):
        find_clock(flow, flights, out=lambda _: None)


def test_chapters_follow_youtube_rules(scenario) -> None:
    flights, _ = scenario
    clock = ClockModel(drift=0.0, offset=10.0)
    chapters = build_chapters(flights, clock, 160, "Intro", lambda k: f"Flight {k}")
    assert chapters == [(0, "Intro"), (10, "Flight 1"), (65, "Flight 2"), (110, "Flight 3")]
    assert format_chapters(chapters).splitlines()[1] == "0:10 Flight 1"
    # The first flight starts immediately and takes the intro's place
    early = ClockModel(drift=0.0, offset=15.0)
    assert build_chapters(flights, early, 160, "Intro", lambda k: f"Flight {k}")[0] == (0, "Flight 1")
    # Omit chapters when fewer than three are possible
    assert build_chapters(flights[:1], clock, 160, "Intro", lambda k: f"Flight {k}") == []
    assert format_clock(3725) == "1:02:05"


def test_overlay_is_deterministic_and_sized(scenario) -> None:
    flights, _ = scenario
    clock = ClockModel(drift=0.0, offset=10.0)
    renderer = OverlayRenderer(flights, clock, duration=60.0, style="current")
    assert renderer.n_frames == 1800
    frame = renderer.render(900)
    assert len(frame) == 1920 * 1080 * 3
    assert renderer.render(900) == frame
    assert renderer.render(0) != frame  # panels are empty before the first flight


def test_osd_overlay_is_deterministic_and_sized(scenario) -> None:
    flights, _ = scenario
    clock = ClockModel(drift=0.0, offset=10.0)
    renderer = OverlayRenderer(flights, clock, duration=60.0, style="osd")
    current = OverlayRenderer(flights, clock, duration=60.0, style="current")
    frame = renderer.render(900)
    assert len(frame) == 1920 * 1080 * 3
    assert renderer.render(0) != frame
    assert renderer.render(900) == frame
    assert current.render(900) != frame


@pytest.mark.parametrize(
    ("frame", "digest"),
    [
        (0, "c6337fe3efe1b08c5e8daded6110af260b7e6f5be168ee38470b56e609411888"),
        (310, "ad55f66f237740b46fa0176a71050d917a00d1574fa0cc9ec7ac1a8fda7eed07"),
        (900, "dfa452d39397e2655bb50e49315ef335f37e47fdb3c590c7acc2e87cc20e1501"),
    ],
)
def test_osd_panel_frame_matches_reference(scenario, frame: int, digest: str) -> None:
    flights, _ = scenario
    clock = ClockModel(drift=0.0, offset=10.0)
    renderer = OverlayRenderer(flights, clock, duration=60.0, style="osd")

    assert hashlib.sha256(renderer.render(frame)).hexdigest() == digest


def test_osd_roll_and_pitch_signs() -> None:
    angle = math.radians(30)
    half_sine = math.sin(angle / 2)
    assert roll_pitch((half_sine, 0, 0)) == pytest.approx((angle, 0))
    assert roll_pitch((0, half_sine, 0)) == pytest.approx((0, -angle))


def test_throttle_lookup_matches_firmware_endpoints() -> None:
    ys, xs = throttle_lookup({"thr_mid": "28", "thr_expo": "25", "thr_hover": "17"})
    assert ys[0] == 1000 and ys[-1] == 2000 and len(ys) == 12
    assert np.all(np.diff(ys) > 0)
    assert throttle_lookup({"thr_mid": "50"}) is None


def test_window_check_drops_isolated_outlier() -> None:
    from fpv_uploader.sync import _check_residuals

    good = np.array([-0.018, -0.030, -0.008, -0.008, 0.0, -0.002, -0.004, 0.008, -0.012, -0.002, -0.010, 0.020])
    bias, std, worst, outliers = _check_residuals(np.append(good, 0.152))
    assert outliers == 1 and worst <= 0.030 and std < 0.020
    # The windows disagree because the video does not match the logs
    with pytest.raises(SyncError, match=r"10-second window\(s\) agree"):
        _check_residuals(np.array([-0.3, -0.1, 0.0, 0.12, 0.25, -0.2, 0.3, 0.06]))


def test_window_check_measures_outliers_from_the_model() -> None:
    from fpv_uploader.sync import _check_residuals

    # Real residuals (ms) from a flight: the +52 ms window is exactly 50 ms from the +2 ms median. It must be
    # dropped as an outlier, not kept and then fail the max check.
    ms = [-4, 12, 2, 8, -2, 10, -2, 20, 4, -10, -20, 2, -8, -24, -16, 0, -12, -12, -8, 8,
          -2, 2, 8, 2, 8, 52, 2, 0, 20, 0, 20, 12, 6, 6, 6, 16, 4, -4, 8, 16]
    bias, std, worst, outliers = _check_residuals(np.array(ms) / 1000)
    assert outliers == 1 and worst <= 0.024
