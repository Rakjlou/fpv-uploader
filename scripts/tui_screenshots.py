"""Capture seven review screens from an in-memory station."""

import argparse
import asyncio
from pathlib import Path

import numpy as np
from PIL import Image

from fpv_uploader.config import Config
from fpv_uploader.console import JobObserver
from fpv_uploader.flightdata import Flight
from fpv_uploader.importer import Device as ImportDevice, Phase
from fpv_uploader.pipeline import PublishPreview
from fpv_uploader.render_sidecar import RenderSidecar, RenderTrack
from fpv_uploader.sources import Source
from fpv_uploader.sync import synchronize
from fpv_uploader.trim import Timeline
from fpv_uploader.tui import FpvUploaderApp
from fpv_uploader.tui.model import Clip, Device, ImportJob, Job, Lane, Links, Log, Recording, Status
from fpv_uploader.tui.preview import PreviewFrame, Telemetry
from fpv_uploader.tui.station import Station

DOCS = Path(__file__).resolve().parents[1] / "docs"
EXAMPLE = Path("FPV library")


def synthetic_trace():
    """Run the real sync on an invented flight whose image motion follows its gyro."""
    rng = np.random.default_rng(7)
    t = 20 + np.arange(0, 90, 1 / 800)
    kernel = np.hanning(161)
    gyro = np.stack([np.convolve(rng.normal(size=len(t)), kernel / kernel.sum(), "same")
                     for _ in range(3)], 1) * 2000
    times = np.arange(0, 80, 1 / 30)
    mean = np.stack([np.interp(times + 22.4, t, axis) for axis in gyro.T], 1)
    motion = -mean[:-1, ::-1] * np.diff(times)[:, None] * 0.7
    motion += rng.normal(0, 0.15 * np.abs(motion) + 0.3)
    flow = np.column_stack((times[:-1], times[1:], motion))

    class Collect(JobObserver):
        wants_sync = True
        items = []
        sync = items.append

        def message(self, text):
            pass

    synchronize(flow, [[Flight(t, gyro, *[None] * 9)]], Collect())
    return Collect.items


class ScreenshotStation(Station):
    """Fill the same view data as a live station without starting any workers."""

    def __init__(self):
        super().__init__(EXAMPLE / "settings.yaml")
        self.cfg = Config(videos_dir=EXAMPLE / "Clips", output_dir=EXAMPLE / "Renders",
                          done_dir=EXAMPLE / "Archive", tracks_dir=EXAMPLE / "Music", playlist_id="flights")
        self._loaded = self._revision
        self.drone = Device("BTFL 4.5.2", lamp="ready")
        self.card = Device("DVR", lamp="ready")
        self.youtube = Device("Air75 Pilot", "Signed in", "ready")
        self.port, self.card_root = "COM4", Path("DVR")
        self._card_scan = self.card_root, self._card_revision, []
        self.flash, self.flash_total = 12_200_000, 16_000_000
        self.playlists = {"flights": "FPV flights", "practice": "Practice packs"}
        self.clips = [Clip(self.card_root / name, size, seconds, imported, not imported)
                      for name, size, seconds, imported in (
                          ("PICT0007.AVI", 568_000_000, 412, False),
                          ("PICT0008.AVI", 356_000_000, 244, False),
                          ("PICT0006.AVI", 976_000_000, 720, True),
                      )]

    def start(self):
        pass

    def prepare_publish(self, *args, **kwargs):
        pass

    def show_import_progress(self):
        card, drone = Lane(ImportDevice.CARD, Phase.VERIFYING), Lane(ImportDevice.DRONE, Phase.COPYING)
        card.meter.update(300_000_000, 924_000_000, 1)
        drone.meter.update(4_270_000, self.flash, 1)
        drone.meter.started, drone.meter.rate = 1, 90_000
        self.drone.lamp = self.card.lamp = "busy"
        self.import_job = ImportJob(self.plan, True,
                                    {ImportDevice.CARD: card, ImportDevice.DRONE: drone})
        self.add_event("Downloading blackbox logs over USB (about 90 KB/s)")

    def show_links(self):
        folder = self.cfg.videos_dir / "flight_2026-12-24_143959"
        self.links = Links(folder, self.clips[:2], [
            Log(1, 1, 32, "68%", {"PICT0007.AVI"}), Log(2, 1, 44, "90%", {"PICT0007.AVI", "PICT0008.AVI"}),
            Log(3, 2, 28, "81%"), Log(4, 2, 55, "100%"),
        ])
        self.add_event("Link the blackbox logs to the videos.")

    def show_scope(self):
        self.show_render()
        self.recordings[0].render_frame = None
        # The first scene after optical flow, with its final state on screen.
        for item in synthetic_trace():
            self._sync_item(self.recordings[0], item)

    def show_render(self, finished=False):
        folder = self.cfg.videos_dir / "flight_2026-12-24_143959"
        item = Source(folder / self.clips[0].name, folder, [folder / "blackbox.bbl"])
        record = Recording(item.relative, Status.RENDERED if finished else Status.RENDERING, self.clips[0], item)
        self.recordings = [record]
        if finished:
            timeline = Timeline(((200, 3200), (3850, 9800)), 10_300, 25)
            chapters = "0:00 Takeoff\n1:12 Ridge line\n2:36 Final pack"
            record.sidecar = RenderSidecar(1, "example", [
                RenderTrack("north.mp3", "North Loop", "FPV music library"),
                RenderTrack("rain.mp3", "After the Rain", "FPV music library"),
            ], 2, chapters, timeline.duration, timeline, 200_000_000,
                {"overlay_style": "osd", "trim_idle": True})
            record.preview = PublishPreview(90, "Air75II - Flight #90",
                                            "Music\n- North Loop\n- After the Rain\n\n" + chapters)
            with Image.open(DOCS / "overlay.jpg") as source:
                record.image = source.convert("RGB")
                record.image.thumbnail((240, 160))
        else:
            with Image.open(DOCS / "overlay.jpg") as source:
                image = source.crop((160, 0, 1120, 720)).convert("RGB")
                image.thumbnail((320, 240))
            record.render_frame = PreviewFrame(image, 162, 146, Telemetry(
                .56, .12, -.18, .24, 4.7, 3.8, -82, -14, 23, 326, 1.6, 781, 3.1,
                (29000, 33000, 31000, 35000)))
            record.render = Job()
            for phase, result in (("DECODE LOGS", "10 flight(s), 360 s armed"),
                                  ("OPTICAL FLOW", "10,306 frames"), ("SYNC LOCK", "21 matching windows"),
                                  ("TRIM", "Trimmed 0:54 of 6:52"), ("FRAMES", "")):
                record.render.begin(phase)
                record.render.step.result = result
            record.render.step.meter.update(3670, 8950, 1)
        self.add_event("Rendered video: flight_2026-12-24_143959_PICT0007.mov" if finished else
                       "  Rendering 1920x1080 video with telemetry (H.264)")


async def main(folder):
    folder.mkdir(parents=True, exist_ok=True)
    for name, stage in (("import", 1), ("import-running", 1), ("link", 2),
                        ("render", 2), ("scope", 2), ("publish", 3), ("auto", 1)):
        station = ScreenshotStation()
        app = FpvUploaderApp(station.config_path, station=station)
        app.animation_level = "none"
        app.stage = stage
        if name == "import":
            station.clips = station.clips[:1]
        elif name == "auto":
            station.clips = []
            station.flash = 0
            station.set_auto(True)
        elif name == "import-running":
            station.show_import_progress()
        elif name == "link":
            station.show_links()
            app.linking = True
        elif name == "scope":
            station.show_scope()
        elif name in ("render", "publish"):
            station.show_render(finished=name == "publish")
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            app.save_screenshot(f"tui-{name}.svg", str(folder))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DOCS)
    asyncio.run(main(parser.parse_args().output))
