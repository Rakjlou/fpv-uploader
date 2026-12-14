import pytest
from PIL import Image

from fpv_uploader.config import Config
from fpv_uploader.thumbnail import _choose, compose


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
