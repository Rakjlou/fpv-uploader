import shutil
import subprocess
from dataclasses import asdict, replace
from pathlib import Path

import pytest
import yaml

from fpv_uploader.cli import main
from fpv_uploader.config import Config
from fpv_uploader.media import media_duration, probe
from fpv_uploader.tracks import Track, TracksError, load_tracks, sync_tracks, validate_tracks


@pytest.fixture(scope="session")
def audio_files(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:
        pytest.skip("Generating tracks requires ffmpeg and ffprobe")

    directory = tmp_path_factory.mktemp("tracks")
    for frequency, filename, metadata in (
        (440, "Has Tags - Other.mp3", ["-metadata", "title=Echo ©", "-metadata", "artist=Sound Waves"]),
        (550, "Title - Artist.mp3", []),
        (660, "No Separator.MP3", []),
    ):
        subprocess.run(
            [
                ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=12",
                *metadata, directory / filename,
            ],
            check=True,
        )
    return directory, Path(ffprobe)


@pytest.fixture
def cfg(tmp_path: Path, audio_files: tuple[Path, Path]) -> Config:
    directory, ffprobe = audio_files
    return Config(tracks_dir=directory, tracks_file=tmp_path / "tracks.yaml", ffprobe_path=ffprobe)


@pytest.fixture
def catalog() -> list[Track]:
    return [
        Track("Title - Artist.mp3", "Title", "Artist", 12.0, "youtube-audio-library"),
        Track("No Separator.MP3", "No Separator", "Unknown", 12.0, "youtube-audio-library"),
        Track("Has Tags - Other.mp3", "Echo ©", "Sound Waves", 12.0, "youtube-audio-library"),
    ]


def test_load_and_validate_keep_catalog_order(cfg: Config, catalog: list[Track]) -> None:
    cfg.tracks_file.write_text(
        yaml.safe_dump({"tracks": [asdict(track) for track in catalog]}, allow_unicode=True),
        encoding="utf-8",
    )

    loaded = load_tracks(cfg)

    assert loaded == catalog
    assert validate_tracks(cfg, loaded) == catalog
    assert loaded[0].path(cfg) == cfg.tracks_dir / "Title - Artist.mp3"


def test_validate_lists_every_file_without_entry(cfg: Config, catalog: list[Track]) -> None:
    with pytest.raises(TracksError) as exc_info:
        validate_tracks(cfg, catalog[:1])

    message = str(exc_info.value)
    assert "No Separator.MP3" in message
    assert "Has Tags - Other.mp3" in message
    assert "fpv-uploader tracks sync" in message


def test_validate_ignores_hidden_audio_files(tmp_path: Path, catalog: list[Track]) -> None:
    cfg = Config(tracks_dir=tmp_path)
    track = replace(catalog[0], file="song.mp3")
    for name in ("song.mp3", "._song.mp3", ".DS_Store"):
        (tmp_path / name).touch()

    assert validate_tracks(cfg, [track]) == [track]


def test_validate_reports_bad_license(cfg: Config, catalog: list[Track]) -> None:
    catalog[0] = replace(catalog[0], license="cc-by")

    with pytest.raises(TracksError, match=r"Title - Artist\.mp3.*license.*cc-by"):
        validate_tracks(cfg, catalog)


def test_validate_warns_and_excludes_orphan(cfg: Config, catalog: list[Track]) -> None:
    orphan = replace(catalog[0], file="Absent.mp3")
    warnings: list[str] = []

    assert validate_tracks(cfg, [orphan, *catalog], warnings=warnings) == catalog
    assert warnings == ["Skipped orphaned tracks.yaml entry: Absent.mp3"]


def test_validate_crossfade_minimum(cfg: Config, catalog: list[Track]) -> None:
    catalog[0] = replace(catalog[0], duration=2 * cfg.crossfade_seconds)
    assert validate_tracks(cfg, catalog) == catalog

    catalog[0] = replace(catalog[0], duration=catalog[0].duration - 0.01)
    with pytest.raises(TracksError, match=r"Title - Artist\.mp3.*duration too short.*10 s"):
        validate_tracks(cfg, catalog)


def test_validate_groups_errors(cfg: Config, catalog: list[Track]) -> None:
    cfg.tracks_file.write_text(
        "tracks:\n"
        "- file: Title - Artist.mp3\n"
        "  title:\n"
        "  artist: ' '\n"
        "  duration: 0\n"
        "  license: cc-by\n",
        encoding="utf-8",
    )

    with pytest.raises(TracksError) as exc_info:
        validate_tracks(cfg, load_tracks(cfg))

    message = str(exc_info.value)
    for part in (catalog[1].file, catalog[2].file, "license", "title", "artist", "duration", "No usable tracks"):
        assert part in message


def test_sync_adds_and_preserves_existing_entries(
    cfg: Config, audio_files: tuple[Path, Path], catalog: list[Track]
) -> None:
    _, ffprobe = audio_files
    manual = replace(catalog[0], title="Corrected title", artist="Corrected artist", duration=11.2, license="cc-by")
    orphan = replace(catalog[0], file="Old track.mp3")
    cfg.tracks_file.write_text(
        yaml.safe_dump({"tracks": [asdict(manual), asdict(orphan)]}, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    added = sync_tracks(cfg, ffprobe)

    assert [track.file for track in added] == [catalog[2].file, catalog[1].file]
    assert [(track.title, track.artist) for track in added] == [("Echo ©", "Sound Waves"), ("No Separator", "Unknown")]
    assert all(track.license == "youtube-audio-library" for track in added)
    assert [track.duration for track in added] == [
        round(media_duration(probe(ffprobe, track.path(cfg))), 2) for track in added
    ]
    assert load_tracks(cfg) == [*added, orphan, manual]
    entries = yaml.safe_load(cfg.tracks_file.read_text(encoding="utf-8"))["tracks"]
    assert all(list(entry) == ["file", "title", "artist", "duration", "license"] for entry in entries)
    assert list(cfg.tracks_file.parent.glob("*.tmp")) == []


def test_sync_creates_catalog_and_is_idempotent(cfg: Config, audio_files: tuple[Path, Path]) -> None:
    _, ffprobe = audio_files

    added = sync_tracks(cfg, ffprobe)
    original = cfg.tracks_file.read_bytes()

    assert len(added) == 3
    assert (added[-1].title, added[-1].artist) == ("Title", "Artist")
    assert validate_tracks(cfg, load_tracks(cfg)) == added
    assert sync_tracks(cfg, ffprobe) == []
    assert cfg.tracks_file.read_bytes() == original


def test_cli_tracks_sync(cfg: Config, capsys: pytest.CaptureFixture[str]) -> None:
    config_path = cfg.tracks_file.with_name("config.yaml")
    config_path.write_text(
        yaml.safe_dump({"tracks_dir": str(cfg.tracks_dir), "ffprobe_path": str(cfg.ffprobe_path)}),
        encoding="utf-8",
    )
    command = ["tracks", "sync", "--config", str(config_path)]

    assert main(command) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Echo © — Sound Waves",
        "No Separator — Unknown (unknown artist)",
        "Title — Artist",
    ]
    assert main(command) == 0
    assert capsys.readouterr().out == "tracks.yaml is up to date\n"
