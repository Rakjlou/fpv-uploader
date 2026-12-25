import asyncio
import sys
from pathlib import Path
from queue import SimpleQueue
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image
from textual.app import App

from fpv_uploader.console import JobObserver
from fpv_uploader.overlay import TRAIL
from fpv_uploader.render import _run_with_frames
from fpv_uploader.tui import preview
from fpv_uploader.tui.model import Job, Recording, Status
from fpv_uploader.tui.preview import PreviewFrame, RenderPreview, Telemetry, compose_preview, snapshot
from fpv_uploader.tui.station import StationObserver
from fpv_uploader.trim import Timeline


def overlay_frames(timeline=None):
    n_source = 90
    n = n_source + TRAIL
    data = {key: np.full(n, np.nan) for key in ("amps", "volts", "dbm", "rate", "gforce")}
    data |= {"sticks": np.full((n, 4), np.nan), "quat": np.zeros((n, 3)), "rpm": np.full((n, 4), np.nan)}
    data["amps"][TRAIL:] = np.arange(n_source)  # the source frame number
    data["rpm"][:] = (1000, 2000, 3000, 4000)
    return SimpleNamespace(fps=30, n_source=n_source, timeline=timeline, data=data,
                           peak_rate=np.full(n, np.nan), peak_g=np.full(n, np.nan))


def test_snapshot_follows_trim():
    seconds, output, telemetry = snapshot(overlay_frames(Timeline(((30, 40), (60, 70)), 90, 30)), 12 / 30)
    assert (seconds, output) == pytest.approx((62 / 30, 12 / 30))
    assert telemetry.amps == 62
    assert telemetry.volts is None and telemetry.throttle is None
    assert (telemetry.roll, telemetry.pitch) == pytest.approx((0, 0))
    assert telemetry.rpm == (4000, 2000, 3000, 1000)  # FL, FR, RL, RR


def test_snapshot_without_telemetry():
    assert snapshot(None, 1) == (1, 1, None)


def test_unreadable_source_has_no_picture(tmp_path):
    assert preview.read_picture(tmp_path / "missing.avi", 1) is None


def observed(monkeypatch, clock):
    reads = []
    monkeypatch.setattr(preview, "read_picture", lambda source, seconds: reads.append(seconds))
    station = SimpleNamespace(clock=lambda: clock[0], _events=SimpleQueue())
    job = Job()
    record = Recording("flight", Status.RENDERING, render=job)
    record.render_frame = None
    return StationObserver(station, job, record), reads


def deliver(observer):
    observer._sampler.join(5)
    handle, args = observer.station._events.get_nowait()
    handle(*args)


def test_observer_throttles_before_any_work(monkeypatch):
    clock = [10.0]
    observer, reads = observed(monkeypatch, clock)
    snapshots = []
    monkeypatch.setattr(preview, "snapshot", lambda frames, t: snapshots.append(t) or (t, t, None))

    observer.preview(Path("a.avi"), 0.0)
    deliver(observer)
    clock[0] += observer.PREVIEW_INTERVAL / 2
    observer.preview(Path("a.avi"), 0.5)
    clock[0] += observer.PREVIEW_INTERVAL
    observer.preview(Path("a.avi"), 1.0)
    deliver(observer)

    assert snapshots == [0, 1]
    assert reads == [0, 1]
    assert observer.record.render_frame.seconds == 1
    assert observer.station._events.empty()


@pytest.mark.parametrize("end", ["done", "cancelled", "replaced"])
def test_late_sample_is_dropped(monkeypatch, end):
    observer, _ = observed(monkeypatch, [0.0])
    observer.preview(Path("a.avi"), 0, overlay_frames())
    if end == "done":
        observer.job.done = True
    elif end == "cancelled":
        observer.job.cancelled.set()
    else:
        observer.record.render = Job()
    deliver(observer)
    assert observer.record.render_frame is None


def test_preview_failure_does_not_reach_the_render(monkeypatch):
    observer, _ = observed(monkeypatch, [0.0])
    observer.preview(Path("a.avi"), 0, object())  # not a frame source
    assert observer.station._events.empty()


def test_render_loop_offers_every_written_frame():
    offered = []

    class Observer(JobObserver):
        wants_preview = True

        def preview(self, source, seconds, frames=None):
            offered.append((source, seconds))

    frames = SimpleNamespace(fps=30, n_frames=3, render=lambda k: b"x")
    command = [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"]
    _run_with_frames(command, Path("a.avi"), frames, Observer())
    assert offered == [(Path("a.avi"), k / 30) for k in range(3)]


@pytest.mark.parametrize(("width", "height"), [(76, 9), (110, 16), (180, 26)])
def test_layout_fits_and_keeps_both_columns(width, height):
    telemetry = Telemetry(0.5, -1, 0, 1, 99.9, 16.8, -120, -180, 90, 2000, 12.3, 2000, 12.3, (55000,) * 4)
    frame = PreviewFrame(Image.new("RGB", preview.PICTURE_SIZE, "red"), 3600, 1800, telemetry)
    lines = compose_preview(frame, width, height).split("\n")
    assert len(lines) == height
    assert all(line.cell_len <= width for line in lines)
    text = "\n".join(line.plain for line in lines)
    for label in ("THR", "RSSI", "-120 dBm", "out 30:00", "ROLL", "RL  55", "▀"):
        assert label in text


def test_widget_paints_only_new_frames():
    record = Recording("flight", Status.RENDERING)
    record.render_frame = PreviewFrame(None, 1, 1, Telemetry())

    class Host(App):
        CSS = "RenderPreview { height: 1fr; }"

        def compose(self):
            yield RenderPreview(record)

    async def run():
        async with Host().run_test(size=(100, 16)) as pilot:
            widget = pilot.app.query_one(RenderPreview)
            widget.paint()
            first = widget.shown
            assert "No picture" in first.plain and "--" in first.plain
            widget.paint()
            assert widget.shown is first
            record.render_frame = PreviewFrame(None, 2, 2, Telemetry(amps=7))
            widget.paint()
            assert "7.0 A" in widget.shown.plain
            record.render_frame = None
            widget.paint()
            assert widget.shown.plain == ""

    asyncio.run(run())


def test_decodes_local_video_sample(sample_video):
    picture = preview.read_picture(sample_video, 2.5)
    assert picture.size == preview.PICTURE_SIZE
    assert picture.mode == "RGB"


def test_stream_copy_progress_uses_output_time(ffmpeg_binaries, sample_video):
    from fpv_uploader.render import _run_copy

    class Preview(JobObserver):
        wants_preview = True

        def __init__(self):
            self.times = []

        def preview(self, source, seconds, frames=None):
            assert source == sample_video and frames is None
            self.times.append(seconds)

    observer = Preview()
    ffmpeg, _ = ffmpeg_binaries
    command = [str(ffmpeg), "-nostdin", "-re", "-i", str(sample_video), "-t", "1.5",
               "-an", "-c:v", "copy", "-f", "null", "-"]
    _run_copy(command, sample_video, 1.5, observer)
    assert observer.times[0] == 0 and observer.times[-1] > 0
