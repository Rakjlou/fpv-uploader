from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from fpv_uploader import thumbnail
from fpv_uploader.config import Config
from fpv_uploader.overlay import FPS
from fpv_uploader.thumbnail import _choose, compose
from fpv_uploader.trim import Timeline


@pytest.mark.parametrize("number", [74, 1234])
def test_compose_is_deterministic(number: int) -> None:
    frame = Image.new("RGB", (640, 480), "steelblue")
    cfg = Config()

    image = compose(frame, number, cfg)

    assert image.size == (1280, 720)
    assert image.mode == "RGB"
    assert image.tobytes() == compose(frame, number, cfg).tobytes()


def test_choose_picks_the_sharpest_candidate_at_or_above_median_motion() -> None:
    candidates = [
        (10.0, 0.0, 1000.0),  # Sharp, static STATS screen.
        (20.0, 3.0, 12.0),
        (30.0, 9.0, 5.0),
    ]

    assert _choose(candidates) == 20.0


def test_compose_crops_a_4_by_3_dvr_frame_to_16_by_9() -> None:
    frame = Image.new("RGB", (720, 576))

    assert compose(frame, 74, Config(aspect="4:3")).size == (1280, 720)


def test_thumbnail_seeks_only_within_kept_footage(monkeypatch: pytest.MonkeyPatch) -> None:
    timeline = Timeline(((2 * FPS, 7 * FPS), (17 * FPS, 22 * FPS)), 26 * FPS, FPS)
    times = []
    png = BytesIO()
    Image.new("RGB", (4, 4)).save(png, format="PNG")

    def extract(ffmpeg, source, seconds, options):
        times.append(seconds)
        if "png" in options:
            return png.getvalue()
        width, height = thumbnail.FRAME_ANALYSIS_SIZE_PX
        return bytes(2 * width * height)

    monkeypatch.setattr(thumbnail, "_extract_frames", extract)
    thumbnail.video_frame(Path("ffmpeg"), Path("ffprobe"), Path("flight.avi"), timeline.duration, to_source=timeline.to_source)

    candidates = times[:-1]
    assert candidates[0] == 3
    assert candidates[len(candidates) // 2] == 17
    assert candidates[-1] == 21
    assert all(2 <= t < 7 or 17 <= t < 22 for t in candidates)
    assert times[-1] in candidates
