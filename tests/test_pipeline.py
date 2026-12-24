import json
import random
import shutil
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from PIL import Image

from fpv_uploader import pipeline, thumbnail
from fpv_uploader.config import Config
from fpv_uploader.errors import FpvError
from fpv_uploader.overlay import FPS
from fpv_uploader.state import State, VideoRecord, file_sha256, load_state, save_state
from fpv_uploader.tracks import Track
from fpv_uploader.trim import Timeline
from fpv_uploader.youtube import YouTubeClient


class FakeYouTubeClient(YouTubeClient):
    def __init__(self, playlist_titles: list[str] | None = None) -> None:
        service = Mock()
        super().__init__(service)
        self.insert = service.playlistItems.return_value.insert
        self.insert.return_value.execute.side_effect = self._playlist_response
        self.uploads: list[tuple[str, str, str]] = []
        self.events: list[tuple[str, str]] = []
        self.titles = list(playlist_titles or [])
        self.playlist_title_calls: list[str] = []
        self._uploaded_titles: dict[str, str] = {}
        self.fail_upload_at: int | None = None
        self.fail_next_playlist = False

    def playlist_titles(self, playlist_id: str) -> list[str]:
        self.playlist_title_calls.append(playlist_id)
        return self.titles.copy()

    def upload(
        self,
        path: Path,
        title: str,
        description: str,
        privacy: str,
        cfg: Config,
        progress: Callable[[str], None] = print,
    ) -> str:
        assert path.is_file()
        self.uploads.append((path.stem, title, privacy))
        if len(self.uploads) == self.fail_upload_at:
            raise FpvError("Simulated upload failure")
        video_id = f"video-{path.stem}"
        self._uploaded_titles[video_id] = title
        self.events.append(("upload", video_id))
        return video_id

    def set_thumbnail(self, video_id: str, path: Path) -> None:
        with Image.open(path) as image:
            assert image.format == "JPEG"
            assert image.size == (1280, 720)
        self.events.append(("thumbnail", video_id))

    def _playlist_response(self) -> dict[str, str]:
        video_id = self.playlist_calls[-1][1]
        self.events.append(("playlist", video_id))
        if self.fail_next_playlist:
            self.fail_next_playlist = False
            raise FpvError("Simulated playlist failure")
        self.titles.append(self._uploaded_titles[video_id])
        return {"id": f"item-{video_id}"}

    @property
    def playlist_calls(self) -> list[tuple[str, str, int]]:
        snippets = [call.kwargs["body"]["snippet"] for call in self.insert.call_args_list]
        return [(item["playlistId"], item["resourceId"]["videoId"], item["position"]) for item in snippets]


@pytest.fixture
def cfg(tmp_path: Path, sample_tracks: tuple[Path, list[Track]]) -> Config:
    tracks_dir, tracks = sample_tracks
    cfg = Config(
        videos_dir=tmp_path / "videos",
        tracks_dir=tracks_dir,
        tracks_file=tmp_path / "tracks.yaml",
        output_dir=tmp_path / "output",
        done_dir=tmp_path / "done",
        state_file=tmp_path / "state.json",
        playlist_id="PL-fpv",
    )
    cfg.videos_dir.mkdir()
    cfg.tracks_file.write_text(yaml.safe_dump({"tracks": [asdict(track) for track in tracks]}), encoding="utf-8")
    return cfg


@pytest.fixture
def add_videos(cfg: Config, sample_video: Path) -> Callable[..., None]:
    def add(*names: str) -> None:
        for name in names:
            path = cfg.videos_dir / name
            shutil.copyfile(sample_video, path)
            # An AVI JUNK chunk gives each file a distinct SHA-256 hash without changing the streams.
            payload = name.encode("ascii")
            payload += b"\0" * (len(payload) % 2)
            chunk = b"JUNK" + len(payload).to_bytes(4, "little") + payload
            with path.open("r+b") as video:
                assert video.read(4) == b"RIFF"
                riff_size = int.from_bytes(video.read(4), "little")
                video.seek(0, 2)
                assert video.tell() == riff_size + 8
                video.write(chunk)
                video.seek(4)
                video.write((riff_size + len(chunk)).to_bytes(4, "little"))

    return add


def test_real_run_processes_videos_in_order_and_is_idempotent(cfg: Config, add_videos: Callable[..., None]) -> None:
    names = ["PICT2.AVI", "PICT3.avi", "PICT10.AVI"]
    add_videos("PICT2.AVI", "PICT10.AVI", "PICT3.avi")
    directory = cfg.videos_dir / "PICT1.AVI"
    directory.mkdir()
    other_file = cfg.videos_dir / "PICT4.txt"
    other_file.touch()
    cfg.video_extensions = [".aVi"]
    client = FakeYouTubeClient()
    messages: list[str] = []

    def connect(config: Config) -> YouTubeClient:
        assert config is cfg
        assert not cfg.output_dir.exists()
        return client

    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=connect,
                        rng=random.Random(0), out=messages.append) == 0

    stems = [Path(name).stem for name in names]
    assert client.uploads == [(stem, f"Air75II - Flight #{i}", "public") for i, stem in enumerate(stems, 25)]
    assert client.playlist_title_calls == ["PL-fpv"] * len(stems)
    assert client.playlist_calls == [("PL-fpv", f"video-{stem}", 0) for stem in stems]
    assert client.events == [(step, f"video-{stem}") for stem in stems for step in ("upload", "thumbnail", "playlist")]
    state = load_state(cfg.state_file)
    assert cfg.state_file.exists()
    records = [state.videos[file_sha256(cfg.done_dir / name)] for name in names]
    for position, record in enumerate(records, start=1):
        stem = Path(record.source).stem
        assert record.source == names[position - 1]
        assert record.index == 24 + position
        assert record.title == f"Air75II - Flight #{record.index}"
        assert record.youtube_id == f"video-{stem}"
        assert record.thumbnail_set is True
        assert record.playlist_item_id == f"item-video-{stem}"
        assert record.tracks
        uploaded_at = datetime.fromisoformat(record.uploaded_at)
        assert uploaded_at.utcoffset() is not None
        assert record.uploaded_at == uploaded_at.isoformat(timespec="seconds")
        assert f"[{position}/3] {record.source} (0:40) → {record.title}" in messages
        assert f"  - {record.title} — https://youtu.be/{record.youtube_id}" in messages
    assert list(cfg.output_dir.iterdir()) == []
    assert set(cfg.videos_dir.iterdir()) == {directory, other_file}

    second_client = FakeYouTubeClient()
    messages.clear()
    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None,
                        client_factory=lambda _: second_client, out=messages.append) == 0
    assert second_client.uploads == second_client.playlist_calls == second_client.playlist_title_calls == []
    assert any("No videos to process" in message for message in messages)


def test_failed_upload_keeps_index_for_retry(cfg: Config, add_videos: Callable[..., None]) -> None:
    add_videos("PICT2.AVI", "PICT10.AVI", "PICT3.avi")
    client = FakeYouTubeClient()
    client.fail_upload_at = 2

    with pytest.raises(FpvError, match="Simulated upload failure"):
        pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: client)

    state = load_state(cfg.state_file)
    assert client.uploads == [("PICT2", "Air75II - Flight #25", "public"),
                              ("PICT3", "Air75II - Flight #26", "public")]
    assert [record.source for record in state.videos.values()] == ["PICT2.AVI"]
    assert (cfg.done_dir / "PICT2.AVI").is_file()
    assert (cfg.videos_dir / "PICT3.avi").is_file()
    assert (cfg.videos_dir / "PICT10.AVI").is_file()
    assert client.playlist_calls == [("PL-fpv", "video-PICT2", 0)]

    retry = FakeYouTubeClient()
    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: retry) == 0
    assert retry.uploads == [("PICT3", "Air75II - Flight #26", "public"),
                             ("PICT10", "Air75II - Flight #27", "public")]
    assert list(cfg.videos_dir.iterdir()) == []


def test_failed_playlist_insertion_resumes_without_upload_or_render(
    cfg: Config, add_videos: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_videos("PICT2.AVI")
    source = cfg.videos_dir / "PICT2.AVI"
    digest = file_sha256(source)
    client = FakeYouTubeClient()
    client.fail_next_playlist = True

    with pytest.raises(FpvError, match="Simulated playlist failure"):
        pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: client)

    state = load_state(cfg.state_file)
    assert cfg.state_file.exists()
    assert client.uploads == [("PICT2", "Air75II - Flight #25", "public")]
    assert state.videos[digest].youtube_id == "video-PICT2"
    assert state.videos[digest].playlist_item_id is None
    assert state.videos[digest].thumbnail_set is True
    assert source.is_file()
    assert (cfg.output_dir / "PICT2.mov").is_file()

    monkeypatch.setattr(pipeline, "render_video", lambda *args: pytest.fail("Rendering started when processing resumed"))
    monkeypatch.setattr(thumbnail, "write", lambda *args, **kwargs: pytest.fail("Thumbnail was already set"))
    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: client) == 0

    assert client.uploads == [("PICT2", "Air75II - Flight #25", "public")]
    assert client.playlist_calls == [("PL-fpv", "video-PICT2", 0)] * 2
    assert client.events.count(("thumbnail", "video-PICT2")) == 1
    assert client.playlist_title_calls == ["PL-fpv"]
    resumed = load_state(cfg.state_file)
    assert resumed.videos[digest].index == state.videos[digest].index == 25
    assert resumed.videos[digest].playlist_item_id == "item-video-PICT2"
    assert resumed.videos[digest].uploaded_at == state.videos[digest].uploaded_at
    assert (cfg.done_dir / source.name).is_file()
    assert not source.exists()
    assert list(cfg.output_dir.glob("*.mov")) == []


def test_legacy_record_already_in_playlist_resumes_with_thumbnail_only(
    cfg: Config, add_videos: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_videos("PICT2.AVI")
    source = cfg.videos_dir / "PICT2.AVI"
    digest = file_sha256(source)
    record = VideoRecord(
        source=source.name, index=41, title="Air75II - Flight #41", youtube_id="video-PICT2",
        playlist_item_id="item-video-PICT2", tracks=[], uploaded_at="2026-11-28T17:00:00+01:00",
    )
    data = asdict(State(audio_cursor=0, videos={digest: record}))
    del data["videos"][digest]["thumbnail_set"]
    cfg.state_file.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(pipeline, "render_video", lambda *args: pytest.fail("Unexpected render on resume"))
    client = FakeYouTubeClient()
    write_thumbnail = Mock(wraps=thumbnail.write)
    monkeypatch.setattr(thumbnail, "write", write_thumbnail)

    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: client) == 0

    assert client.events == [("thumbnail", record.youtube_id)]
    assert write_thumbnail.call_args.args[3] == record.index
    assert write_thumbnail.call_args.kwargs["duration"] is None
    assert write_thumbnail.call_args.kwargs["to_source"] is None
    assert load_state(cfg.state_file).videos[digest] == replace(record, thumbnail_set=True)
    assert (cfg.done_dir / source.name).is_file()
    assert list(cfg.output_dir.iterdir()) == []


def test_dry_run_renders_and_advances_index_and_cursor_only_in_memory(
    cfg: Config, add_videos: Callable[..., None], sample_tracks: tuple[Path, list[Track]], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_videos("PICT2.AVI", "PICT10.AVI", "PICT3.avi")
    cfg.playlist_id = None
    cfg.audio_mode = "loop"
    cfg.description_template = "Flight {n}\n{tracklist}"
    _, tracks = sample_tracks
    orphan = replace(tracks[0], file="Absent.mp3")
    cfg.tracks_file.write_text(yaml.safe_dump({"tracks": [asdict(track) for track in [orphan, *tracks]]}), encoding="utf-8")
    messages: list[str] = []
    monkeypatch.setattr(thumbnail, "video_duration", lambda *args: pytest.fail("Thumbnail probed a known duration"))

    assert pipeline.run(cfg, dry_run=True, unlisted=False, state_path=None,
                        client_factory=lambda _: pytest.fail("Attempted to connect to YouTube"),
                        out=messages.append) == 0

    assert not cfg.state_file.exists()
    assert not cfg.done_dir.exists()
    assert {path.name for path in cfg.videos_dir.iterdir()} == {"PICT2.AVI", "PICT3.avi", "PICT10.AVI"}
    assert {path.name for path in cfg.output_dir.iterdir()} == {
        f"{stem}.{extension}" for stem in ("PICT2", "PICT3", "PICT10") for extension in ("mov", "jpg")
    }
    assert messages[0] == "Warning: Skipped orphaned tracks.yaml entry: Absent.mp3"
    assert messages.count("Render only: flight numbers are provisional and use only local state and start_index.") == 1
    assert messages[-1] == f"Rendered 3 video(s) to {cfg.output_dir}. Nothing was uploaded."
    for i, name in enumerate(("PICT2.AVI", "PICT3.avi", "PICT10.AVI")):
        assert f"[{i + 1}/3] {name} (0:40) → Air75II - Flight #{25 + i}" in messages
        tracklist = "\n".join(f"- {tracks[j % 3].title} — Test" for j in range(i, i + 4))
        assert f"Flight {25 + i}\n{tracklist}" in messages
        render_message = f"Rendered video: {cfg.output_dir / Path(name).with_suffix('.mov')}"
        jpeg = cfg.output_dir / Path(name).with_suffix(".jpg")
        assert messages[messages.index(render_message) + 1] == f"Thumbnail: {jpeg}"
        with Image.open(jpeg) as image:
            assert image.format == "JPEG"
            assert image.size == (1280, 720)


def test_unlisted_and_relative_state_override(
    cfg: Config, add_videos: Callable[..., None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_videos("PICT2.AVI")
    cfg.start_index = 40
    cwd = tmp_path / "execution"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    client = FakeYouTubeClient()

    assert pipeline.run(cfg, dry_run=False, unlisted=True, state_path=Path("other.json"),
                        client_factory=lambda _: client) == 0

    assert client.uploads == [("PICT2", "Air75II - Flight #40", "unlisted")]
    assert (cwd / "other.json").is_file()
    assert not (tmp_path / "other.json").exists()
    assert not cfg.state_file.exists()


def test_number_uses_highest_playlist_title_after_render(
    cfg: Config, add_videos: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_videos("PICT2.AVI")
    client = FakeYouTubeClient(["Air75II - Flight #26", "Other video", "Private video", "Deleted video"])
    render = pipeline.render_video

    def render_with_playlist_update(*args, **kwargs):
        rendered = render(*args, **kwargs)
        client.titles.append("Air75II - Flight #30")
        return rendered

    monkeypatch.setattr(pipeline, "render_video", render_with_playlist_update)

    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: client) == 0

    assert client.uploads == [("PICT2", "Air75II - Flight #31", "public")]


@pytest.mark.parametrize(
    ("playlist_index", "local_index", "expected"),
    [(30, 27, 31), (30, 39, 40), (15, 20, 25)],
)
def test_number_uses_playlist_pending_record_and_start_index(
    cfg: Config, add_videos: Callable[..., None], playlist_index: int, local_index: int, expected: int
) -> None:
    add_videos("PICT2.AVI")
    pending = VideoRecord(
        source="PICT1.AVI",
        index=local_index,
        title=f"Air75II - Flight #{local_index}",
        youtube_id="video-PICT1",
        playlist_item_id=None,
        tracks=[],
        uploaded_at="2026-11-28T17:00:00+01:00",
    )
    save_state(cfg.state_file, State(audio_cursor=0, videos={"a" * 64: pending}))
    client = FakeYouTubeClient([f"Air75II - Flight #{playlist_index}"])

    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: client) == 0

    assert client.uploads == [("PICT2", f"Air75II - Flight #{expected}", "public")]


def test_loop_cursor_persists_between_runs(
    cfg: Config, add_videos: Callable[..., None], sample_tracks: tuple[Path, list[Track]]
) -> None:
    cfg.audio_mode = "loop"
    _, tracks = sample_tracks
    client = FakeYouTubeClient()
    add_videos("PICT2.AVI")

    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: client) == 0
    first = load_state(cfg.state_file)
    assert first.audio_cursor == 1
    assert next(iter(first.videos.values())).tracks == [track.file for track in [*tracks, tracks[0]]]

    add_videos("PICT3.avi")
    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: client) == 0
    second = load_state(cfg.state_file)
    assert second.audio_cursor == 2
    record = second.videos[file_sha256(cfg.done_dir / "PICT3.avi")]
    assert record.tracks == [tracks[i].file for i in (1, 2, 0, 1)]


def test_missing_playlist_stops_before_connection_and_render(cfg: Config, add_videos: Callable[..., None]) -> None:
    add_videos("PICT2.AVI")
    cfg.playlist_id = None

    with pytest.raises(FpvError, match=r"fpv-uploader playlists.*playlist_id in config\.yaml"):
        pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None,
                     client_factory=lambda _: pytest.fail("Attempted to connect to YouTube"))

    assert not cfg.output_dir.exists()
    assert not cfg.state_file.exists()


def test_already_done_source_is_only_moved_and_collisions_are_preserved(
    cfg: Config, add_videos: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_videos("PICT2.AVI")
    client = FakeYouTubeClient()
    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: client) == 0
    done_file = cfg.done_dir / "PICT2.AVI"
    source = cfg.videos_dir / done_file.name
    shutil.copyfile(done_file, source)
    collision = cfg.done_dir / "PICT2 (1).AVI"
    collision.write_bytes(b"collision")
    saved = cfg.state_file.read_bytes()
    monkeypatch.setattr(pipeline, "render_video", lambda *args: pytest.fail("Rendered a video that was already processed"))

    assert pipeline.run(cfg, dry_run=True, unlisted=False, state_path=None,
                        client_factory=lambda _: pytest.fail("Attempted to connect to YouTube")) == 0
    assert source.is_file()
    assert cfg.state_file.read_bytes() == saved

    retry = FakeYouTubeClient()
    messages: list[str] = []
    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None,
                        client_factory=lambda _: retry, out=messages.append) == 0
    assert not source.exists()
    assert file_sha256(cfg.done_dir / "PICT2 (2).AVI") == file_sha256(done_file)
    assert collision.read_bytes() == b"collision"
    assert cfg.state_file.read_bytes() == saved
    assert retry.uploads == retry.playlist_calls == []
    assert "1 video(s) already processed" in messages


def test_flight_folders_are_processed_and_archived(
    cfg: Config, add_videos: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_videos("PICT1.AVI", "PICT2.AVI")
    flight = cfg.videos_dir / "flight_a"
    flight.mkdir()
    (cfg.videos_dir / "PICT1.AVI").rename(flight / "PICT1.AVI")
    (flight / "btfl_001.bbl").write_bytes(b"logs")
    plain = cfg.videos_dir / "flight_b"
    plain.mkdir()
    (cfg.videos_dir / "PICT2.AVI").rename(plain / "PICT2.AVI")
    prepared = []

    def fake_prepare(ffmpeg, ffprobe, source, duration, config, out, progress):
        prepared.append(source.relative)
        return None, "0:00 Intro\n0:12 Flight 1\n0:30 Flight 2"

    monkeypatch.setattr(pipeline, "_prepare_overlay", fake_prepare)
    client = FakeYouTubeClient()
    descriptions = []
    upload = client.upload

    def capture(path, title, description, privacy, config, progress=print):
        descriptions.append(description)
        return upload(path, title, description, privacy, config, progress)

    client.upload = capture
    messages: list[str] = []
    assert pipeline.run(cfg, dry_run=False, unlisted=False, state_path=None, client_factory=lambda _: client,
                        rng=random.Random(0), out=messages.append) == 0

    assert prepared == ["flight_a/PICT1.AVI"]
    assert [stem for stem, _, _ in client.uploads] == ["flight_a_PICT1", "flight_b_PICT2"]
    assert "Chapters:\n0:00 Intro\n0:12 Flight 1\n0:30 Flight 2" in descriptions[0]
    assert "Chapters" not in descriptions[1]
    state = load_state(cfg.state_file)
    assert sorted(record.source for record in state.videos.values()) == ["flight_a/PICT1.AVI", "flight_b/PICT2.AVI"]
    assert (cfg.done_dir / "flight_a" / "btfl_001.bbl").is_file()
    assert (cfg.done_dir / "flight_a" / "PICT1.AVI").is_file()
    assert (cfg.done_dir / "flight_b" / "PICT2.AVI").is_file()
    assert list(cfg.videos_dir.iterdir()) == []
    assert "[1/2] flight_a/PICT1.AVI (0:40) → Air75II - Flight #25" in messages


def test_trimmed_flight_uses_output_duration_for_soundtrack_and_thumbnail(
    cfg: Config, add_videos: Callable[..., None], monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_videos("PICT1.AVI")
    flight = cfg.videos_dir / "flight"
    flight.mkdir()
    (cfg.videos_dir / "PICT1.AVI").rename(flight / "PICT1.AVI")
    (flight / "blackbox.bbl").touch()
    timeline = Timeline(((FPS, 12 * FPS),), 40 * FPS, FPS)
    overlay = SimpleNamespace(timeline=timeline)
    monkeypatch.setattr(pipeline, "_prepare_overlay", lambda *args: (overlay, ""))
    render = Mock(return_value=cfg.output_dir / "flight_PICT1.mov")
    write = Mock()
    monkeypatch.setattr(pipeline, "render_video", render)
    monkeypatch.setattr(thumbnail, "write", write)

    assert pipeline.run(cfg, dry_run=True, unlisted=False, state_path=None) == 0

    assert len(render.call_args.args[3]) == 1
    assert render.call_args.kwargs["overlay"] is overlay
    assert write.call_args.kwargs["duration"] == timeline.duration
    assert write.call_args.kwargs["to_source"] == timeline.to_source


def test_finish_video_removes_folder_left_with_only_finder_metadata(tmp_path: Path) -> None:
    folder = tmp_path / "videos" / "session"
    folder.mkdir(parents=True)
    video = folder / "PICT0001.AVI"
    video.write_bytes(b"video")
    (folder / ".DS_Store").write_bytes(b"finder")
    done_dir = tmp_path / "done"

    pipeline._finish_video(pipeline.Source(video, folder), done_dir)

    assert not folder.exists()
    assert (done_dir / "session" / "PICT0001.AVI").read_bytes() == b"video"


def test_finish_video_keeps_folder_with_remaining_videos(tmp_path: Path) -> None:
    folder = tmp_path / "videos" / "session"
    folder.mkdir(parents=True)
    video = folder / "PICT0001.AVI"
    video.write_bytes(b"video")
    (folder / "PICT0002.AVI").write_bytes(b"next")
    (folder / ".DS_Store").write_bytes(b"finder")

    pipeline._finish_video(pipeline.Source(video, folder), tmp_path / "done")

    assert sorted(p.name for p in folder.iterdir()) == [".DS_Store", "PICT0002.AVI"]
