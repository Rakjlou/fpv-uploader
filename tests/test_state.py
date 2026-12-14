import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from fpv_uploader import state as state_module
from fpv_uploader.errors import FpvError
from fpv_uploader.state import State, VideoRecord, file_sha256, load_state, save_state


@pytest.fixture
def state() -> State:
    record = VideoRecord(
        source="PICT0048.AVI",
        index=25,
        title="Air75II - Flight #25",
        youtube_id="abc123",
        playlist_item_id=None,
        tracks=["Echo © - Sound Waves.mp3"],
        uploaded_at="2026-11-28T17:00:00+01:00",
    )
    return State(
        audio_cursor=2,
        videos={
            "a" * 64: record,
            "b" * 64: replace(
                record,
                source="PICT0049.AVI",
                index=26,
                title="Air75II - Flight #26",
                youtube_id="def456",
                playlist_item_id="PLI123",
            ),
        },
    )


def test_load_state_defaults_when_missing(tmp_path: Path) -> None:
    path = tmp_path / "state.json"

    state = load_state(path)

    assert state == State(audio_cursor=0)
    assert not path.exists()


def test_load_state_ignores_legacy_next_index(tmp_path: Path, state: State) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({**asdict(state), "next_index": 27}), encoding="utf-8")

    assert load_state(path) == state
    assert path.exists()


def test_state_round_trip(tmp_path: Path, state: State) -> None:
    path = tmp_path / "nested" / "state.json"

    save_state(path, state)

    raw = path.read_text(encoding="utf-8")
    saved = json.loads(raw)
    assert saved == asdict(state)
    assert "next_index" not in saved
    assert '  "version": 1,' in raw.splitlines()
    assert "Echo © - Sound Waves.mp3" in raw
    assert load_state(path) == state
    assert path.exists()
    assert list(path.parent.iterdir()) == [path]


def test_thumbnail_set_must_be_boolean(tmp_path: Path, state: State) -> None:
    path = tmp_path / "state.json"
    data = asdict(state)
    next(iter(data["videos"].values()))["thumbnail_set"] = "true"
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(FpvError, match="Invalid video record"):
        load_state(path)


def test_replace_failure_preserves_existing_state(
    tmp_path: Path, state: State, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    save_state(path, state)
    original = path.read_bytes()
    updated = replace(state, audio_cursor=3)

    def fail_replace(source: Path, destination: Path) -> None:
        assert source.parent == path.parent
        assert destination == path
        assert json.loads(source.read_text(encoding="utf-8")) == asdict(updated)
        raise OSError("Simulated replacement failure")

    monkeypatch.setattr(state_module.os, "replace", fail_replace)

    with pytest.raises(OSError, match="Simulated replacement failure"):
        save_state(path, updated)

    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('{"version":', "Invalid JSON"),
        ('{"version": 2}', "Unknown state file version"),
        ('{"version": true}', "Unknown state file version"),
        ('{"version": 1, "audio_cursor": 0, "videos": {"abc": {}}}', "Invalid video record"),
    ],
)
def test_load_rejects_corrupt_state(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "state.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(FpvError, match=message):
        load_state(path)

    assert path.read_text(encoding="utf-8") == content


def test_file_sha256(tmp_path: Path) -> None:
    path = tmp_path / "sample.avi"
    path.write_bytes(b"abc")

    assert file_sha256(path) == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
