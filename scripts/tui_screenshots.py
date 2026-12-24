"""Write docs/tui-home.svg and docs/tui-render.svg for the README.

Run from the repo root with `uv run python scripts/tui_screenshots.py`.
The home screen shows a typical state after an import on any machine.
The render screen replays real output so it can be captured without a flight.
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

from fpv_uploader import tui
from fpv_uploader.config import Config

DOCS = Path(__file__).resolve().parents[1] / "docs"
RENDER_OUTPUT = """Render only: flight numbers are provisional and use only local state and start_index.
[1/1] flight/PICT0002.AVI (6:52): flight folder
  1 blackbox log file(s)
    blackbox.bbl: 10 log(s)
    10 flight(s), 360 s armed
  Synchronizing video with blackbox logs
    10306 frame(s) present (2047 missing)
    Optical flow: 100%
    Global search: offset +15.93 s, drift +2.5 ms/s, peak score 1.95x the runner-up
    Refined offset: +15.938 s, drift: +2.45 ms/s
    21 matching 10-second window(s), mean residual +1.0 ms, standard deviation 8.1 ms, max 20.0 ms
    → Video started 15.94 s after the drone powered on, clock drift +2.45 ms/s
    Trimmed 0:57 of 6:52: 0:00-0:08, 2:10-2:38, 4:42-4:50, 6:39-6:52
    Flight data covers 87% of the video
  6 chapter(s)
  Rendering 1920x1080 video with telemetry (H.264)
    Rendering: 100%
[1/1] flight/PICT0002.AVI (6:52) → Air75II - Flight #25
  - Tiburtina — Schwartzy
  - Sizzr — Schwartzy
  - Tiburtina — Schwartzy
Rendered video: output\\flight_PICT0002.mov
Thumbnail: output\\flight_PICT0002.jpg
Rendered 1 video(s) to output. Nothing was uploaded.
"""


def render_command(_action: str, _config: Path) -> list[str]:
    code = "import sys; sys.stdout.buffer.write(sys.argv[1].encode('utf-8'))"
    return [sys.executable, "-c", code, RENDER_OUTPUT]


async def main() -> None:
    config = Path("config.yaml")
    with patch.multiple(
        tui,
        load_config=lambda _: Config(),
        _drone_status=lambda: "detected",
        _card_status=lambda _: "E:\\ (1 videos)",
        _video_count=lambda _: 1,
        _youtube_status=lambda _: "authorized",
    ):
        app = tui.FpvUploaderApp(config, command_for=render_command)
        async with app.run_test(size=(104, 20)) as pilot:
            await pilot.pause()
            app.save_screenshot("tui-home.svg", str(DOCS))

        app = tui.FpvUploaderApp(config, command_for=render_command)
        async with app.run_test(size=(104, 36)) as pilot:
            await pilot.click("#publish")
            await pilot.pause()
            await pilot.click("#render")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            screen = app.screen
            if (
                not isinstance(screen, tui.TaskScreen)
                or screen.process is None
                or screen.process.returncode != 0
            ):
                raise RuntimeError("Could not replay the render output.")
            app.save_screenshot("tui-render.svg", str(DOCS))


if __name__ == "__main__":
    asyncio.run(main())
