import numpy as np
import pytest

from fpv_uploader.chapters import build_chapters
from fpv_uploader.flightdata import Flight
from fpv_uploader.overlay import FPS, TRAIL, OverlayRenderer, frame_count
from fpv_uploader.sync import ClockModel
from fpv_uploader.trim import Timeline, build_timeline

CLOCK = ClockModel(0.0, 0.0)


def make_flight(start: float, stop: float, *, throttle: float = 0.5, clean: bool = True) -> Flight:
    t = np.arange(round(start * FPS), round(stop * FPS)) / FPS
    return Flight(
        t=t, gyro=np.zeros((len(t), 3)), sticks=np.tile([0, throttle, 0, 0], (len(t), 1)),
        quat=None, motor=None, rpm=np.full((len(t), 4), 12000.0), rate=np.zeros(len(t)), gforce=None,
        amps=None, volts=None, dbm=None, ended_cleanly=clean,
    )


def as_frames(*ranges: tuple[float, float]) -> tuple[tuple[int, int], ...]:
    return tuple((round(a * FPS), round(b * FPS)) for a, b in ranges)


def test_trims_between_flights_with_exact_margins_and_synced_clock() -> None:
    flights = [make_flight(6, 17), make_flight(31, 44)]
    clock = ClockModel(0.002, 10.0)
    for flight in flights:
        flight.t = clock.to_fc(flight.t)
    timeline = build_timeline(flights, clock, 50 * FPS, FPS)

    assert timeline.has_cuts
    assert timeline.keep == as_frames((4.5, 19), (29.5, 46))
    assert timeline.cuts == as_frames((0, 4.5), (19, 29.5), (46, 50))


@pytest.mark.parametrize("across_armings", [False, True])
def test_bridges_a_two_and_a_half_second_throttle_chop(across_armings: bool) -> None:
    if across_armings:
        flights = [make_flight(5, 10), make_flight(12.5, 18)]
    else:
        flight = make_flight(5, 18)
        flight.sticks[(10 <= flight.t) & (flight.t < 12.5), 1] = 0
        flights = [flight]
    timeline = build_timeline(flights, CLOCK, 25 * FPS, FPS)

    assert timeline.keep == as_frames((3.5, 20))


def test_keeps_a_long_coasting_dive() -> None:
    flight = make_flight(5, 45)
    dive = (15 <= flight.t) & (flight.t < 33)
    flight.sticks[dive, 1] = 0
    flight.gyro[dive, 0] = 50
    # A dive has calm moments, but they are shorter than a stay on the ground.
    flight.gyro[(20 <= flight.t) & (flight.t < 22), 0] = 0
    timeline = build_timeline([flight], CLOCK, 50 * FPS, FPS)

    assert timeline.keep == as_frames((3.5, 47))


def test_cuts_ground_time_after_landing_without_disarming() -> None:
    flight = make_flight(5, 45)
    flight.sticks[(15 <= flight.t) & (flight.t < 33), 1] = 0
    flight.gyro[(15 <= flight.t) & (flight.t < 20), 0] = 50  # The drone coasts down for 5 s, then sits still.
    timeline = build_timeline([flight], CLOCK, 50 * FPS, FPS)

    assert timeline.keep == as_frames((3.5, 22), (31.5, 47))


def test_shaking_after_the_last_powered_frame_does_not_extend_the_flight() -> None:
    flight = make_flight(5, 25)
    flight.sticks[flight.t >= 17, 1] = 0
    flight.gyro[flight.t >= 17] = 200
    timeline = build_timeline([flight], CLOCK, 50 * FPS, FPS)

    assert timeline.keep == as_frames((3.5, 19))


def test_drops_a_crash_flip_arming() -> None:
    flip = make_flight(22, 32, throttle=0)
    flip.gyro[:] = 200
    timeline = build_timeline([make_flight(5, 17), flip], CLOCK, 50 * FPS, FPS)

    assert timeline.keep == as_frames((3.5, 19))


def test_drops_short_arming_and_accepts_flight_without_rpm() -> None:
    flights = [make_flight(5, 17), make_flight(22, 26), make_flight(34, 46)]
    flights[-1].rpm = None
    timeline = build_timeline(flights, CLOCK, 50 * FPS, FPS)

    assert timeline.keep == as_frames((3.5, 19), (32.5, 48))


@pytest.mark.parametrize("next_arming", [None, 35])
def test_unclean_log_protects_arming_and_following_gap(next_arming: int | None) -> None:
    flight = make_flight(6, 20, clean=False)
    flight.sticks[flight.t < 10, 1] = 0
    flights = [flight]
    if next_arming is not None:
        flights.append(make_flight(next_arming, next_arming + 3))
    timeline = build_timeline(flights, CLOCK, 50 * FPS, FPS)

    assert timeline.keep == as_frames((6, next_arming or 50))


def test_no_detected_flight_keeps_everything() -> None:
    slow_motors = make_flight(5, 20)
    slow_motors.rpm[:] = [10000, 8000, 8000, 6000]
    idle_stick = make_flight(25, 40, throttle=0.15)
    timeline = build_timeline([slow_motors, idle_stick], CLOCK, 50 * FPS, FPS)

    assert timeline is None


def test_missing_sticks_keeps_the_arming() -> None:
    flight = make_flight(6, 15, throttle=0)
    flight.sticks = None
    flight.rpm[:] = 0
    timeline = build_timeline([flight], CLOCK, 25 * FPS, FPS)

    assert timeline.keep == as_frames((4.5, 17))


def test_short_cuts_are_skipped_even_at_video_edges() -> None:
    flights = [make_flight(3, 13), make_flight(18, 30)]
    timeline = build_timeline(flights, CLOCK, frame_count(33.5), FPS)

    assert not timeline.has_cuts
    assert timeline.keep == as_frames((0, 33.5))


def test_timeline_maps_source_and_output_times() -> None:
    timeline = Timeline(as_frames((2, 10), (15, 26)), 30 * FPS, FPS)

    assert timeline.n_output == 19 * FPS
    assert timeline.duration == 19
    np.testing.assert_array_equal(timeline.source_frames(), np.r_[60:300, 450:780])
    assert [timeline.to_output(s) for s in (0, 2, 5, 10, 12, 15, 15.5, 26, 30)] == [
        0, 0, 3, 8, 8, 8, 8.5, 19, 19,
    ]
    assert [timeline.to_source(s) for s in (0, 3, 8, 8.5, 19)] == [2, 5, 15, 15.5, 26]
    # This boundary is inexact when seconds are converted back to a floating-point frame index.
    subsecond = Timeline(((123, 246), (250, 280)), 300, FPS)
    assert subsecond.to_output(246 / FPS) == subsecond.to_output(248 / FPS) == 123 / FPS
    assert subsecond.to_source(123 / FPS) == 250 / FPS


def test_render_maps_output_frames_to_source_with_source_telemetry() -> None:
    flight = make_flight(0, 12)
    flight.rate[:] = np.arange(len(flight.t))
    timeline = Timeline(as_frames((1, 3), (6, 9)), 12 * FPS, FPS)
    renderer = OverlayRenderer([flight], CLOCK, 12, style="osd", timeline=timeline)
    renderer._render_osd = lambda panel, i, buffer: (i, panel.peak_rate[i])

    assert renderer.n_frames == 5 * FPS
    assert renderer.covered_frames() == 12 * FPS
    assert renderer.render(2 * FPS - 1) == (3 * FPS - 1 + TRAIL, 3 * FPS - 1)
    assert renderer.render(2 * FPS) == (6 * FPS + TRAIL, 6 * FPS)


def test_chapters_use_output_starts_and_minimum_duration() -> None:
    flights = [make_flight(12, 30), make_flight(39, 59), make_flight(70, 88), make_flight(100, 120)]
    flights[1].sticks[flights[1].t < 51, 1] = 0
    timeline = build_timeline(flights, CLOCK, 130 * FPS, FPS)

    chapters = build_chapters(flights, CLOCK, 130, "Intro", lambda k: f"Flight {k}", timeline=timeline)
    assert chapters == [(0, "Flight 1"), (34, "Flight 2"), (56, "Flight 3")]
