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
        pytest.skip("ffmpeg et ffprobe sont nécessaires pour générer les morceaux")

    directory = tmp_path_factory.mktemp("tracks")
    for frequency, filename, metadata in (
        (440, "Avec tags - Autre.mp3", ["-metadata", "title=Écho", "-metadata", "artist=Les Ondes"]),
        (550, "Titre - Artiste.mp3", []),
        (660, "Sans séparateur.MP3", []),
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
        Track("Titre - Artiste.mp3", "Titre", "Artiste", 12.0, "youtube-audio-library"),
        Track("Sans séparateur.MP3", "Sans séparateur", "Unknown", 12.0, "youtube-audio-library"),
        Track("Avec tags - Autre.mp3", "Écho", "Les Ondes", 12.0, "youtube-audio-library"),
    ]


def test_load_and_validate_keep_catalog_order(cfg: Config, catalog: list[Track]) -> None:
    cfg.tracks_file.write_text(
        yaml.safe_dump({"tracks": [asdict(track) for track in catalog]}, allow_unicode=True),
        encoding="utf-8",
    )

    loaded = load_tracks(cfg)

    assert loaded == catalog
    assert validate_tracks(cfg, loaded) == catalog
    assert loaded[0].path(cfg) == cfg.tracks_dir / "Titre - Artiste.mp3"


def test_validate_lists_every_file_without_entry(cfg: Config, catalog: list[Track]) -> None:
    with pytest.raises(TracksError) as exc_info:
        validate_tracks(cfg, catalog[:1])

    message = str(exc_info.value)
    assert "Sans séparateur.MP3" in message
    assert "Avec tags - Autre.mp3" in message
    assert "fpv-uploader tracks sync" in message


def test_validate_reports_bad_license(cfg: Config, catalog: list[Track]) -> None:
    catalog[0] = replace(catalog[0], license="cc-by")

    with pytest.raises(TracksError, match=r"Titre - Artiste\.mp3.*licence.*cc-by"):
        validate_tracks(cfg, catalog)


def test_validate_warns_and_excludes_orphan(cfg: Config, catalog: list[Track]) -> None:
    orphan = replace(catalog[0], file="Absent.mp3")
    warnings: list[str] = []

    assert validate_tracks(cfg, [orphan, *catalog], warnings=warnings) == catalog
    assert warnings == ["Entrée orpheline ignorée : Absent.mp3"]


def test_validate_crossfade_minimum(cfg: Config, catalog: list[Track]) -> None:
    catalog[0] = replace(catalog[0], duration=2 * cfg.crossfade_seconds)
    assert validate_tracks(cfg, catalog) == catalog

    catalog[0] = replace(catalog[0], duration=catalog[0].duration - 0.01)
    with pytest.raises(TracksError, match=r"Titre - Artiste\.mp3.*durée trop courte.*10 s"):
        validate_tracks(cfg, catalog)


def test_validate_groups_errors(cfg: Config, catalog: list[Track]) -> None:
    cfg.tracks_file.write_text(
        "tracks:\n"
        "- file: Titre - Artiste.mp3\n"
        "  title:\n"
        "  artist: ' '\n"
        "  duration: 0\n"
        "  license: cc-by\n",
        encoding="utf-8",
    )

    with pytest.raises(TracksError) as exc_info:
        validate_tracks(cfg, load_tracks(cfg))

    message = str(exc_info.value)
    for part in (catalog[1].file, catalog[2].file, "licence", "title", "artist", "durée", "Aucun morceau utilisable"):
        assert part in message


def test_sync_adds_and_preserves_existing_entries(
    cfg: Config, audio_files: tuple[Path, Path], catalog: list[Track]
) -> None:
    _, ffprobe = audio_files
    manual = replace(catalog[0], title="Titre corrigé", artist="Artiste corrigé", duration=11.2, license="cc-by")
    orphan = replace(catalog[0], file="Ancien morceau.mp3")
    cfg.tracks_file.write_text(
        yaml.safe_dump({"tracks": [asdict(manual), asdict(orphan)]}, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    added = sync_tracks(cfg, ffprobe)

    assert [track.file for track in added] == [catalog[2].file, catalog[1].file]
    assert [(track.title, track.artist) for track in added] == [("Écho", "Les Ondes"), ("Sans séparateur", "Unknown")]
    assert all(track.license == "youtube-audio-library" for track in added)
    assert [track.duration for track in added] == [
        round(media_duration(probe(ffprobe, track.path(cfg))), 2) for track in added
    ]
    assert load_tracks(cfg) == [orphan, *added, manual]
    entries = yaml.safe_load(cfg.tracks_file.read_text(encoding="utf-8"))["tracks"]
    assert all(list(entry) == ["file", "title", "artist", "duration", "license"] for entry in entries)
    assert list(cfg.tracks_file.parent.glob("*.tmp")) == []


def test_sync_creates_catalog_and_is_idempotent(cfg: Config, audio_files: tuple[Path, Path]) -> None:
    _, ffprobe = audio_files

    added = sync_tracks(cfg, ffprobe)
    original = cfg.tracks_file.read_bytes()

    assert len(added) == 3
    assert (added[-1].title, added[-1].artist) == ("Titre", "Artiste")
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
        "Écho — Les Ondes",
        "Sans séparateur — Unknown (artiste inconnu)",
        "Titre — Artiste",
    ]
    assert main(command) == 0
    assert capsys.readouterr().out == "tracks.yaml est à jour\n"
