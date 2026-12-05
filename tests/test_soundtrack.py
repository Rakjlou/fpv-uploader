import random
from dataclasses import replace
from itertools import pairwise

import pytest

from fpv_uploader.errors import FpvError
from fpv_uploader.soundtrack import pick, pick_loop, pick_random, useful_duration
from fpv_uploader.tracks import Track


@pytest.fixture
def tracks() -> list[Track]:
    return [
        Track("A.mp3", "A", "Artist A", 15.0, "youtube-audio-library"),
        Track("B.mp3", "B", "Artist B", 12.0, "youtube-audio-library"),
        Track("C.mp3", "C", "Artist C", 20.0, "youtube-audio-library"),
    ]


def test_useful_duration(tracks: list[Track]) -> None:
    assert useful_duration([], 5) == 0
    assert useful_duration(tracks[:1], 5) == 15
    assert useful_duration(tracks, 5) == 37
    assert useful_duration(tracks, 0) == 47


@pytest.mark.parametrize("duration", [10, 100, 515])
def test_random_covers_duration_without_consecutive_repeats(
    tracks: list[Track], duration: float
) -> None:
    for seed in range(200):
        selected = pick_random(tracks, duration, 5, random.Random(seed))

        assert useful_duration(selected, 5) >= duration + 1
        assert useful_duration(selected[:-1], 5) < duration + 1
        assert all(first.file != second.file for first, second in pairwise(selected))


def test_random_compares_tracks_by_file(tracks: list[Track]) -> None:
    alternate_entry = replace(tracks[0], title="Alternate title")
    catalog = [tracks[0], alternate_entry, tracks[1]]

    selected = pick_random(catalog, 100, 5, random.Random(1))

    assert all(first.file != second.file for first, second in pairwise(selected))
    with pytest.raises(FpvError, match=r"tracks\.yaml has no track that differs from the previous one"):
        pick_random(catalog[:2], 100, 5, random.Random(1))


def test_random_can_repeat_a_single_track(tracks: list[Track]) -> None:
    selected = pick_random(tracks[:1], 34, 5, random.Random(0))

    assert selected == tracks[:1] * 3
    assert useful_duration(selected, 5) == 35


def test_loop_keeps_cursor_across_three_calls(tracks: list[Track]) -> None:
    first, cursor = pick_loop(tracks, 21, 5, 0)
    assert first == tracks[:2]
    assert cursor == 2

    second, cursor = pick_loop(tracks, 29, 5, cursor)
    assert second == [tracks[2], tracks[0]]
    assert cursor == 1

    third, cursor = pick_loop(tracks, 38, 5, cursor)
    assert third == [tracks[1], tracks[2], tracks[0], tracks[1]]
    assert cursor == 2


def test_loop_wraps_large_cursor(tracks: list[Track]) -> None:
    assert pick_loop(tracks, 11, 5, 7) == ([tracks[1]], 2)


def test_pick_dispatches_and_keeps_cursor_in_random_mode(tracks: list[Track]) -> None:
    expected = pick_random(tracks, 21, 5, random.Random(1))

    assert pick("random", tracks, 21, 5, random.Random(1), cursor=7) == (expected, 7)
    assert pick("loop", tracks, 21, 5, random.Random(1), cursor=7) == ([tracks[1], tracks[2]], 0)


@pytest.mark.parametrize("mode", ["random", "loop"])
def test_pick_rejects_empty_catalog(mode: str) -> None:
    with pytest.raises(FpvError, match="No usable tracks"):
        pick(mode, [], 10, 5, random.Random(0))


def test_pick_rejects_unknown_mode(tracks: list[Track]) -> None:
    with pytest.raises(FpvError, match="Unknown audio mode"):
        pick("unknown", tracks, 10, 5, random.Random(0))
