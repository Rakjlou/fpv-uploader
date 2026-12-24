import json
import random
import shutil
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from PIL import Image

from fpv_uploader import flightdata, pipeline, render as render_module, sync, thumbnail
from fpv_uploader.config import Config, ConfigError
from fpv_uploader.console import ConsoleObserver, JobObserver, ProgressFn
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
        progress: ProgressFn | None = None,
    ) -> str:
        assert path.is_file()
        if progress is not None:
            progress(0, path.stat().st_size)
        self.uploads.append((path.stem, title, privacy))
        if len(self.uploads) == self.fail_upload_at:
            raise FpvError("Simulated upload failure")
        video_id = f"video-{path.stem}"
        self._uploaded_titles[video_id] = title
        self.events.append(("upload", video_id))
        if progress is not None:
            progress(path.stat().st_size, path.stat().st_size)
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


def _pipeline_config(tmp_path: Path, tracks_dir: Path | None = None) -> Config:
    cfg = Config(
        videos_dir=tmp_path / "videos",
        tracks_dir=tmp_path / "tracks" if tracks_dir is None else tracks_dir,
        tracks_file=tmp_path / "tracks.yaml",
        output_dir=tmp_path / "output",
        done_dir=tmp_path / "done",
        state_file=tmp_path / "state.json",
        playlist_id="PL-fpv",
    )
    cfg.videos_dir.mkdir()
    return cfg


@pytest.fixture
def cfg(tmp_path: Path, sample_tracks: tuple[Path, list[Track]]) -> Config:
    tracks_dir, tracks = sample_tracks
    cfg = _pipeline_config(tmp_path, tracks_dir)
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

    assert pipeline.run(cfg, client_factory=connect, rng=random.Random(0), observer=ConsoleObserver(messages.append)) == 0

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
    assert pipeline.run(cfg, client_factory=lambda _: second_client, observer=ConsoleObserver(messages.append)) == 0
    assert second_client.uploads == second_client.playlist_calls == second_client.playlist_title_calls == []
    assert any("No videos to process" in message for message in messages)


def test_failed_upload_keeps_index_for_retry(cfg: Config, add_videos: Callable[..., None]) -> None:
    add_videos("PICT2.AVI", "PICT10.AVI", "PICT3.avi")
    client = FakeYouTubeClient()
    client.fail_upload_at = 2

    with pytest.raises(FpvError, match="Simulated upload failure"):
        pipeline.run(cfg, client_factory=lambda _: client)

    state = load_state(cfg.state_file)
    assert client.uploads == [("PICT2", "Air75II - Flight #25", "public"),
                              ("PICT3", "Air75II - Flight #26", "public")]
    assert [record.source for record in state.videos.values()] == ["PICT2.AVI"]
    assert (cfg.done_dir / "PICT2.AVI").is_file()
    assert (cfg.videos_dir / "PICT3.avi").is_file()
    assert (cfg.videos_dir / "PICT10.AVI").is_file()
    assert client.playlist_calls == [("PL-fpv", "video-PICT2", 0)]

    retry = FakeYouTubeClient()
    assert pipeline.run(cfg, client_factory=lambda _: retry) == 0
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
        pipeline.run(cfg, client_factory=lambda _: client)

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
    assert pipeline.run(cfg, client_factory=lambda _: client) == 0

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

    assert pipeline.run(cfg, client_factory=lambda _: client) == 0

    assert client.events == [("thumbnail", record.youtube_id)]
    assert write_thumbnail.call_args.args[3] == record.index
    assert write_thumbnail.call_args.kwargs["duration"] is None
    assert write_thumbnail.call_args.kwargs["to_source"] is None
    assert load_state(cfg.state_file).videos[digest] == replace(record, thumbnail_set=True)
    assert (cfg.done_dir / source.name).is_file()
    assert list(cfg.output_dir.iterdir()) == []


def test_render_advances_provisional_index_and_cursor_without_saving_state(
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
    monkeypatch.setattr(pipeline.youtube, "connect", lambda _: pytest.fail("Attempted to connect to YouTube"))

    assert pipeline.render(cfg, observer=ConsoleObserver(messages.append)) == 0

    assert not cfg.state_file.exists()
    assert not cfg.done_dir.exists()
    assert {path.name for path in cfg.videos_dir.iterdir()} == {"PICT2.AVI", "PICT3.avi", "PICT10.AVI"}
    assert {path.name for path in cfg.output_dir.iterdir()} == {
        f"{stem}.{extension}" for stem in ("PICT2", "PICT3", "PICT10") for extension in ("mov", "jpg", "json")
    }
    assert messages[0] == "Warning: Skipped orphaned tracks.yaml entry: Absent.mp3"
    assert messages.count("Render only: flight numbers are provisional and use only local state and start_index.") == 1
    assert messages[-1] == f"Rendered 3 video(s) to {cfg.output_dir}. Nothing was uploaded."
    for i, name in enumerate(("PICT2.AVI", "PICT3.avi", "PICT10.AVI")):
        assert f"[{i + 1}/3] {name} (0:40) → Air75II - Flight #{25 + i}" in messages
        tracklist = "\n".join(f"- {tracks[j % 3].title} — Test" for j in range(i, i + 4))
        assert f"Flight {25 + i}\n{tracklist}" in messages
        render_message = f"Rendered video: {cfg.output_dir / Path(name).with_suffix('.mov')}"
        jpeg = pipeline.thumbnail_path(cfg.output_dir / name)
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

    assert pipeline.run(cfg, unlisted=True, state_path=Path("other.json"),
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

    assert pipeline.run(cfg, client_factory=lambda _: client) == 0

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

    assert pipeline.run(cfg, client_factory=lambda _: client) == 0

    assert client.uploads == [("PICT2", f"Air75II - Flight #{expected}", "public")]


def test_loop_cursor_persists_between_runs(
    cfg: Config, add_videos: Callable[..., None], sample_tracks: tuple[Path, list[Track]]
) -> None:
    cfg.audio_mode = "loop"
    _, tracks = sample_tracks
    client = FakeYouTubeClient()
    add_videos("PICT2.AVI")

    assert pipeline.run(cfg, client_factory=lambda _: client) == 0
    first = load_state(cfg.state_file)
    assert first.audio_cursor == 4
    assert next(iter(first.videos.values())).tracks == [track.file for track in [*tracks, tracks[0]]]

    add_videos("PICT3.avi")
    assert pipeline.run(cfg, client_factory=lambda _: client) == 0
    second = load_state(cfg.state_file)
    assert second.audio_cursor == 8
    record = second.videos[file_sha256(cfg.done_dir / "PICT3.avi")]
    assert record.tracks == [tracks[i].file for i in (1, 2, 0, 1)]


def test_missing_playlist_stops_before_connection_and_render(cfg: Config, add_videos: Callable[..., None]) -> None:
    add_videos("PICT2.AVI")
    cfg.playlist_id = None

    with pytest.raises(FpvError, match=r"fpv-uploader playlists.*playlist_id in config\.yaml"):
        pipeline.run(cfg, client_factory=lambda _: pytest.fail("Attempted to connect to YouTube"))

    assert not cfg.output_dir.exists()
    assert not cfg.state_file.exists()


def test_already_done_source_is_only_moved_and_collisions_are_preserved(
    cfg: Config, add_videos: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_videos("PICT2.AVI")
    client = FakeYouTubeClient()
    assert pipeline.run(cfg, client_factory=lambda _: client) == 0
    done_file = cfg.done_dir / "PICT2.AVI"
    source = cfg.videos_dir / done_file.name
    shutil.copyfile(done_file, source)
    collision = cfg.done_dir / "PICT2 (1).AVI"
    collision.write_bytes(b"collision")
    saved = cfg.state_file.read_bytes()
    monkeypatch.setattr(pipeline, "render_video", lambda *args: pytest.fail("Rendered a video that was already processed"))

    assert pipeline.render(cfg) == 0
    assert source.is_file()
    assert cfg.state_file.read_bytes() == saved

    retry = FakeYouTubeClient()
    messages: list[str] = []
    assert pipeline.run(cfg, client_factory=lambda _: retry, observer=ConsoleObserver(messages.append)) == 0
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

    def fake_prepare(ffmpeg, ffprobe, source, duration, config, observer):
        prepared.append(source.relative)
        return None, "0:00 Intro\n0:12 Flight 1\n0:30 Flight 2"

    monkeypatch.setattr(pipeline, "_prepare_overlay", fake_prepare)
    client = FakeYouTubeClient()
    descriptions = []
    upload = client.upload

    def capture(path, title, description, privacy, config, progress=None):
        descriptions.append(description)
        return upload(path, title, description, privacy, config, progress)

    client.upload = capture
    messages: list[str] = []
    assert pipeline.run(cfg, client_factory=lambda _: client, rng=random.Random(0), observer=ConsoleObserver(messages.append)) == 0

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
    timeline = Timeline(((FPS, 6 * FPS), (8 * FPS, 14 * FPS)), 40 * FPS, FPS)
    overlay = SimpleNamespace(timeline=timeline)
    monkeypatch.setattr(pipeline, "_prepare_overlay", lambda *args: (overlay, ""))
    cfg.output_dir.mkdir()
    rendered = cfg.output_dir / "flight_PICT1.mov"
    rendered.write_bytes(b"verified render")
    render = Mock(return_value=rendered)
    write = Mock()
    monkeypatch.setattr(pipeline, "render_video", render)
    monkeypatch.setattr(thumbnail, "write", write)

    assert pipeline.render(cfg) == 0

    assert len(render.call_args.args[3]) == 1
    assert render.call_args.kwargs["overlay"] is overlay
    assert write.call_args.kwargs["duration"] == timeline.duration
    assert write.call_args.kwargs["to_source"] == timeline.to_source

    client = FakeYouTubeClient()
    client.set_thumbnail = Mock()
    assert pipeline.publish(cfg, client_factory=lambda _: client) == 0

    render.assert_called_once()
    assert write.call_count == 2
    assert write.call_args.kwargs["duration"] == timeline.duration
    to_source = write.call_args.kwargs["to_source"]
    for seconds in (0, 0.1, 4.99, 5, 5.01, timeline.duration):
        assert to_source(seconds) == timeline.to_source(seconds)


@pytest.fixture
def mock_media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Config, Mock, Mock]:
    cfg = _pipeline_config(tmp_path)
    tracks = [Track(f"{name}.mp3", name, "Test", 60, "youtube-audio-library") for name in "ABC"]
    monkeypatch.setattr(pipeline, "render_tracks", lambda *_: tracks)
    monkeypatch.setattr(pipeline, "resolve_binaries", lambda _: (Path("ffmpeg"), Path("ffprobe")))
    monkeypatch.setattr(pipeline, "video_duration", lambda *_: 40)

    def render_video(_ffmpeg, _ffprobe, source, selected, config, *, name, **kwargs):
        config.output_dir.mkdir(exist_ok=True)
        path = pipeline.render_path(config, name)
        path.write_bytes(b"verified render")
        return path

    def write_thumbnail(_ffmpeg, _ffprobe, _source, _index, _cfg, path, **kwargs):
        Image.new("RGB", (1280, 720)).save(path)

    render = Mock(side_effect=render_video)
    write = Mock(side_effect=write_thumbnail)
    monkeypatch.setattr(pipeline, "render_video", render)
    monkeypatch.setattr(thumbnail, "write", write)
    return cfg, render, write


def test_source_status_reports_saved_render_and_publish_state(mock_media) -> None:
    cfg, _, _ = mock_media
    item = pipeline.Source(cfg.videos_dir / "PICT1.AVI")
    item.video.touch()
    digest = file_sha256(item.video)
    state = State(audio_cursor=0)
    assert pipeline.source_status(cfg, state, item, digest) == pipeline.SourceStatus(pipeline.SourceState.NOT_RENDERED)
    pipeline.render(cfg)
    cfg.trim_idle = False
    status = pipeline.source_status(cfg, state, item, digest)
    assert status.status == pipeline.SourceState.RENDERED and status.record is None
    assert status.sidecar is not None and not status.sidecar.matches_settings(cfg)

    record = VideoRecord(item.relative, 25, "Flight", "id", None, [], "today")
    state.videos[digest] = record
    pipeline.render_path(cfg, item.output_name).unlink()
    status = pipeline.source_status(cfg, state, item, digest)
    assert status.status == pipeline.SourceState.UPLOAD_PENDING
    assert status.record is record and status.record.pending == "thumbnail"
    assert status.sidecar is not None
    record.thumbnail_set = True
    assert pipeline.source_status(cfg, state, item, digest).record.pending == "playlist addition"
    record.playlist_item_id = "entry"
    assert pipeline.source_status(cfg, state, item, digest).status == pipeline.SourceState.ARCHIVE_PENDING


@pytest.mark.parametrize("change", ["edited", "playlist", "local", "title", "description", "blank title"])
def test_publish_preview_rechecks_number_and_validates_edits(mock_media, capsys, change) -> None:
    cfg, _, write = mock_media
    item = pipeline.Source(cfg.videos_dir / "PICT1.AVI")
    item.video.touch()
    digest = file_sha256(item.video)
    pipeline.render(cfg)
    capsys.readouterr()
    write.reset_mock()
    state = State(audio_cursor=0, videos={
        "other": VideoRecord("PICT0.AVI", 40, "Earlier", "earlier", None, [], "today"),
    })
    sidecar = pipeline.source_status(cfg, state, item, digest).sidecar
    client = FakeYouTubeClient(["Air75II - Flight #38"])
    client.upload = Mock(wraps=client.upload)
    preview = pipeline.preview_publish(cfg, sidecar, client.titles, state)
    assert preview.index == 41 and preview.title == "Air75II - Flight #41"
    assert "— Test" in preview.description and capsys.readouterr().out == ""
    preview.title = "My edited flight #41"
    preview.description = "My edited description\nSecond line"
    if change == "playlist":
        client.titles.append("Air75II - Flight #45")
    elif change == "local":
        state.videos["other"].index = 45
    elif change == "title":
        preview.title += "<"
    elif change == "description":
        preview.description = "é" * 2501
    elif change == "blank title":
        preview.title = " "

    def publish():
        return pipeline.publish_source(cfg, item, digest, state=state, state_path=cfg.state_file, client=client,
                                       privacy="private", sidecar=sidecar, preview=preview)

    if change == "edited":
        assert publish().title == preview.title
        assert client.upload.call_args.args[1:4] == (preview.title, preview.description, "private")
        assert write.call_args.args[3] == 41
    else:
        error = pipeline.StalePublishPreview if change in {"playlist", "local"} else ConfigError
        with pytest.raises(error):
            publish()
        client.upload.assert_not_called()
        write.assert_not_called()
        assert not cfg.state_file.exists()


def test_cancellation_at_upload_completion_saves_the_video_id_for_resume(mock_media) -> None:
    cfg, _, _ = mock_media
    item = pipeline.Source(cfg.videos_dir / "PICT1.AVI")
    item.video.touch()
    digest = file_sha256(item.video)
    pipeline.render(cfg)
    client = FakeYouTubeClient()

    class StopAtCompletion(JobObserver):
        def stage(self, name):
            assert name == "PREPARE THUMBNAIL" or name == "UPLOAD"
            self.name = name

        def progress(self, done, total):
            assert self.name == "UPLOAD"
            if done == total:
                raise FpvError("Cancelled")

    with pytest.raises(FpvError, match="Cancelled"):
        pipeline.publish(cfg, client_factory=lambda _: client, observer=StopAtCompletion())
    record = load_state(cfg.state_file).videos[digest]
    assert record.youtube_id == "video-PICT1" and record.pending == "thumbnail"
    assert pipeline.publish(cfg, client_factory=lambda _: client) == 0
    assert len(client.uploads) == 1


@pytest.mark.parametrize("step", ["OPTICAL FLOW", "FRAMES"])
def test_render_cancellation_kills_ffmpeg_and_leaves_no_partial_or_sidecar(tmp_path, monkeypatch, step) -> None:
    cfg = _pipeline_config(tmp_path)
    item = pipeline.Source(cfg.videos_dir / "PICT1.AVI", logs=[tmp_path / "blackbox.bbl"])
    item.video.touch()
    cfg.output_dir.mkdir()
    output = pipeline.render_path(cfg, item.output_name)
    sidecar = pipeline.sidecar_path(output)
    sidecar.write_bytes(b"old metadata")
    part = output.with_suffix(".mov.part")
    child = Mock()
    child.stdin = BytesIO()
    child.stderr = BytesIO()
    child.stdout = BytesIO(bytes(30 * sync.FLOW_W * sync.FLOW_H))
    child.wait.side_effect = lambda: child.kill.assert_called_once()

    def popen(command, **kwargs):
        if step == "FRAMES":
            assert Path(command[-1]) == part
            part.touch()
        assert not sidecar.exists()
        return child

    monkeypatch.setattr(pipeline, "video_duration", lambda *_: 1.0)
    monkeypatch.setattr(render_module.subprocess, "Popen", popen)
    if step == "OPTICAL FLOW":
        monkeypatch.setattr(flightdata, "load_cycles", lambda *args, **kwargs: [[SimpleNamespace(duration=1)]])
        monkeypatch.setattr(sync, "video_frame_times", lambda *_: list(range(30)))
        monkeypatch.setattr(sync.cv2, "goodFeaturesToTrack", lambda *args, **kwargs: None)
    else:
        frames = SimpleNamespace(n_frames=30, fps=30, size=(8, 8), video_box=(0, 8, 8),
                                 ambient=False, timeline=None, render=lambda _: bytes(8 * 8 * 3))
        monkeypatch.setattr(pipeline, "_prepare_overlay", lambda *_: (frames, ""))
        monkeypatch.setattr(render_module, "probe", lambda *_: {
            "format": {"duration": "1"}, "streams": [{"codec_type": "video", "codec_name": "mjpeg"}],
        })

    cancelled = RuntimeError("Cancelled by worker")

    class StopOnProgress(JobObserver):
        def stage(self, name):
            self.name = name

        def progress(self, done, total):
            assert self.name == step
            assert 0 < done <= total
            raise cancelled

    with pytest.raises(RuntimeError) as exc:
        pipeline.render_source(
            cfg, item, "source digest", binaries=(Path("ffmpeg"), Path("ffprobe")),
            tracks=[Track("test.mp3", "Track", "Test", 10, "youtube-audio-library")],
            rng=random.Random(0), audio_cursor=0, observer=StopOnProgress(),
        )
    assert exc.value is cancelled
    child.wait.assert_called_once()
    assert child.stderr.closed
    assert (child.stdout if step == "OPTICAL FLOW" else child.stdin).closed
    assert list(cfg.output_dir.iterdir()) == []


@pytest.mark.parametrize("command", ["publish", "run"])
def test_publishes_reusable_render_with_current_templates_and_final_number(
    mock_media: tuple[Config, Mock, Mock], monkeypatch: pytest.MonkeyPatch, command: str,
) -> None:
    cfg, render, write = mock_media
    source = cfg.videos_dir / "PICT1.AVI"
    source.write_bytes(b"source")
    cfg.audio_mode = "loop"
    assert pipeline.render(cfg) == 0
    render.assert_called_once()
    assert write.call_args.args[3] == 25
    sidecar = json.loads((cfg.output_dir / "PICT1.json").read_text(encoding="utf-8"))
    assert sidecar.keys() == {
        "version", "source_sha256", "tracks", "audio_cursor", "chapters", "output_duration", "timeline",
        "size", "settings",
    }
    assert sidecar["source_sha256"] == file_sha256(source)
    assert sidecar["tracks"] == [{"file": "A.mp3", "title": "A", "artist": "Test"}]
    assert sidecar["audio_cursor"] == 1
    assert sidecar["size"] == (cfg.output_dir / "PICT1.mov").stat().st_size
    assert sidecar["timeline"] is None

    cfg.title_template = "New flight {n}"
    cfg.description_template = "New description for {n}\n{tracklist}"
    monkeypatch.setattr(pipeline, "render_tracks", lambda *_: pytest.fail("Read tracks while reusing a render"))
    client = FakeYouTubeClient(["New flight 40"])
    client.upload = Mock(wraps=client.upload)
    messages = []
    waiting = cfg.videos_dir / "PICT2.AVI"
    if command == "publish":
        waiting.touch()
    assert getattr(pipeline, command)(cfg, client_factory=lambda _: client, observer=ConsoleObserver(messages.append)) == 0

    render.assert_called_once()
    assert write.call_count == 2
    assert write.call_args.args[2:4] == (source, 41)
    assert client.upload.call_args.args[1:3] == ("New flight 41", "New description for 41\n- A — Test")
    assert load_state(cfg.state_file).audio_cursor == sidecar["audio_cursor"]
    assert (cfg.done_dir / source.name).is_file()
    assert list(cfg.output_dir.iterdir()) == []
    if command == "publish":
        assert waiting.is_file()
        assert "[2/2] PICT2.AVI → not rendered" in messages


def test_publish_without_render_reports_how_to_prepare_one(mock_media: tuple[Config, Mock, Mock]) -> None:
    cfg, render, _ = mock_media
    (cfg.videos_dir / "PICT1.AVI").touch()
    messages = []
    assert pipeline.publish(cfg, client_factory=lambda _: pytest.fail("Connected with no render"), observer=ConsoleObserver(messages.append)) == 0
    assert messages == [
        "[1/1] PICT1.AVI → not rendered",
        "Nothing is ready to publish. Run `fpv-uploader render` first.",
    ]
    render.assert_not_called()
    assert not cfg.state_file.exists()
    assert not cfg.output_dir.exists()


@pytest.mark.parametrize(("setting", "value"), [
    ("overlay_style", "current"), ("trim_idle", False), ("audio_mode", "loop"),
    ("crossfade_seconds", 1.5), ("fade_out_seconds", 0), ("audio_bitrate", "256k"), ("aspect", "16:9"),
])
def test_changed_render_settings_require_a_new_render(
    mock_media: tuple[Config, Mock, Mock], setting: str, value: str | float | bool,
) -> None:
    cfg, render, _ = mock_media
    (cfg.videos_dir / "PICT1.AVI").touch()
    assert pipeline.render(cfg) == 0
    setattr(cfg, setting, value)
    messages = []
    assert pipeline.publish(cfg, client_factory=lambda _: pytest.fail("Connected with stale render"), observer=ConsoleObserver(messages.append)) == 0
    assert messages[0] == "[1/1] PICT1.AVI → rendered with other settings, render it again"
    render.assert_called_once()

    client = FakeYouTubeClient()
    assert pipeline.run(cfg, client_factory=lambda _: client) == 0
    assert render.call_count == 2
    assert len(client.uploads) == 1


@pytest.mark.parametrize("damage", ["json", "version", "source", "tracks", "missing", "replacement", "truncation"])
def test_publish_skips_unusable_render(mock_media: tuple[Config, Mock, Mock], damage: str) -> None:
    cfg, render, _ = mock_media
    source = cfg.videos_dir / "PICT1.AVI"
    source.touch()
    assert pipeline.render(cfg) == 0
    mov = cfg.output_dir / "PICT1.mov"
    sidecar = mov.with_suffix(".json")
    if damage == "json":
        sidecar.write_text("{", encoding="utf-8")
    elif damage == "version":
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        sidecar.write_text(json.dumps({**data, "version": data["version"] + 1}), encoding="utf-8")
    elif damage == "source":
        source.write_bytes(b"another source")
    elif damage == "tracks":
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        sidecar.write_text(json.dumps({**data, "tracks": [{"title": "missing fields"}]}), encoding="utf-8")
    elif damage == "missing":
        mov.unlink()
    elif damage == "replacement":
        replacement = mov.with_suffix(".new")
        replacement.write_bytes(b"unrelated file of a different size")
        replacement.replace(mov)
    else:
        with mov.open("r+b") as output:
            output.truncate(1)

    messages = []
    assert pipeline.publish(cfg, client_factory=lambda _: pytest.fail("Connected with damaged render"), observer=ConsoleObserver(messages.append)) == 0
    assert messages[0] == "[1/1] PICT1.AVI → not rendered"
    render.assert_called_once()


def test_interrupted_render_removes_previous_sidecar(mock_media: tuple[Config, Mock, Mock]) -> None:
    cfg, render, _ = mock_media
    (cfg.videos_dir / "PICT1.AVI").touch()
    assert pipeline.render(cfg) == 0
    sidecar = cfg.output_dir / "PICT1.json"
    assert sidecar.is_file()

    def interrupt(*args, **kwargs):
        assert not sidecar.exists()
        (cfg.output_dir / "PICT1.mov").write_bytes(b"new broken mov")
        raise FpvError("Interrupted render")

    render.side_effect = interrupt
    with pytest.raises(FpvError, match="Interrupted render"):
        pipeline.render(cfg, force=True)
    assert not sidecar.exists()
    assert pipeline.publish(cfg, client_factory=lambda _: pytest.fail("Connected with interrupted render")) == 0


def test_render_skips_reusable_render_unless_forced(mock_media: tuple[Config, Mock, Mock]) -> None:
    cfg, render, _ = mock_media
    (cfg.videos_dir / "PICT1.AVI").touch()
    assert pipeline.render(cfg, rng=random.Random(1)) == 0
    first = render.call_args.args[3]
    messages = []
    assert pipeline.render(cfg, observer=ConsoleObserver(messages.append)) == 0
    render.assert_called_once()
    assert "[1/1] PICT1.AVI → already rendered" in messages

    assert pipeline.render(cfg, force=True, rng=random.Random(5)) == 0
    assert render.call_count == 2
    assert render.call_args.args[3] != first


def test_publish_retries_failed_upload_with_the_same_render(mock_media: tuple[Config, Mock, Mock]) -> None:
    cfg, render, _ = mock_media
    (cfg.videos_dir / "PICT1.AVI").touch()
    cfg.audio_mode = "loop"
    assert pipeline.render(cfg) == 0
    client = FakeYouTubeClient()
    client.fail_upload_at = 1
    with pytest.raises(FpvError, match="Simulated upload failure"):
        pipeline.publish(cfg, unlisted=True, client_factory=lambda _: client)
    assert not cfg.state_file.exists()
    assert (cfg.output_dir / "PICT1.json").is_file()

    assert pipeline.publish(cfg, unlisted=True, client_factory=lambda _: client) == 0
    assert client.uploads == [("PICT1", "Air75II - Flight #25", "unlisted")] * 2
    render.assert_called_once()
    assert load_state(cfg.state_file).audio_cursor == 1


@pytest.mark.parametrize("pending", ["thumbnail", "playlist"])
def test_publish_resumes_pending_steps_even_without_mov(mock_media: tuple[Config, Mock, Mock], pending: str) -> None:
    cfg, render, write = mock_media
    (cfg.videos_dir / "PICT1.AVI").touch()
    assert pipeline.render(cfg) == 0
    client = FakeYouTubeClient()
    set_thumbnail = client.set_thumbnail
    if pending == "thumbnail":
        client.set_thumbnail = Mock(side_effect=FpvError("Simulated thumbnail failure"))
    else:
        client.fail_next_playlist = True
    with pytest.raises(FpvError, match=f"Simulated {pending} failure"):
        pipeline.publish(cfg, client_factory=lambda _: client)
    record, = load_state(cfg.state_file).videos.values()
    assert record.thumbnail_set is (pending == "playlist")
    assert record.playlist_item_id is None
    (cfg.output_dir / "PICT1.mov").unlink()
    cfg.start_index = 80
    cfg.trim_idle = False
    client.set_thumbnail = set_thumbnail

    assert pipeline.publish(cfg, client_factory=lambda _: client) == 0
    render.assert_called_once()
    assert len(client.uploads) == 1
    assert write.call_count == (3 if pending == "thumbnail" else 2)
    assert write.call_args.args[3] == 25
    assert write.call_args.kwargs["duration"] == 40
    record, = load_state(cfg.state_file).videos.values()
    assert record.thumbnail_set
    assert record.playlist_item_id
    assert list(cfg.output_dir.iterdir()) == []


def test_render_uses_furthest_pending_loop_cursor_across_wraps(mock_media: tuple[Config, Mock, Mock]) -> None:
    cfg, render, write = mock_media
    cfg.audio_mode = "loop"
    for name in ("PICT1", "PICT3", "PICT4", "PICT2", "PICT5"):
        (cfg.videos_dir / f"{name}.AVI").write_bytes(name.encode())
        assert pipeline.render(cfg) == 0
    assert [call.args[3][0].title for call in render.call_args_list] == ["A", "B", "C", "A", "B"]
    assert [call.args[3] for call in write.call_args_list] == [25, 26, 27, 26, 29]
    assert not cfg.state_file.exists()


def test_run_uses_loop_cursor_from_a_later_pending_render(mock_media: tuple[Config, Mock, Mock]) -> None:
    cfg, render, _ = mock_media
    cfg.audio_mode = "loop"
    (cfg.videos_dir / "PICT2.AVI").write_bytes(b"second")
    assert pipeline.render(cfg) == 0
    (cfg.videos_dir / "PICT1.AVI").write_bytes(b"first")

    client = FakeYouTubeClient()
    assert pipeline.run(cfg, client_factory=lambda _: client) == 0
    assert [call.args[3][0].file for call in render.call_args_list] == ["A.mp3", "B.mp3"]
    assert [upload[0] for upload in client.uploads] == ["PICT1", "PICT2"]
    assert load_state(cfg.state_file).audio_cursor == 2


def test_publishing_out_of_render_order_never_rewinds_the_loop_cursor(mock_media: tuple[Config, Mock, Mock]) -> None:
    cfg, _, _ = mock_media
    cfg.audio_mode = "loop"
    for name in ("PICT2", "PICT1"):
        (cfg.videos_dir / f"{name}.AVI").write_bytes(name.encode())
        assert pipeline.render(cfg) == 0
    client = FakeYouTubeClient()
    assert pipeline.publish(cfg, client_factory=lambda _: client) == 0
    assert [upload[0] for upload in client.uploads] == ["PICT1", "PICT2"]
    assert load_state(cfg.state_file).audio_cursor == 2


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
