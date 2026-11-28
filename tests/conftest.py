import shutil
import subprocess
from pathlib import Path

import pytest

from fpv_uploader.config import Config
from fpv_uploader.tracks import Track


@pytest.fixture(scope="session")
def ffmpeg_binaries() -> tuple[Path, Path]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:
        pytest.skip("ffmpeg et ffprobe sont nécessaires pour les tests de rendu")
    return Path(ffmpeg), Path(ffprobe)


@pytest.fixture(scope="session")
def sample_video(tmp_path_factory: pytest.TempPathFactory, ffmpeg_binaries: tuple[Path, Path]) -> Path:
    ffmpeg, _ = ffmpeg_binaries
    path = tmp_path_factory.mktemp("video") / "test video.avi"
    subprocess.run(
        [
            str(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=size=720x576:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440",
            "-t", "40", "-c:v", "mjpeg", "-c:a", "adpcm_ima_wav", str(path),
        ],
        check=True,
    )
    return path


@pytest.fixture(scope="session")
def sample_tracks(
    tmp_path_factory: pytest.TempPathFactory, ffmpeg_binaries: tuple[Path, Path]
) -> tuple[Path, list[Track]]:
    ffmpeg, _ = ffmpeg_binaries
    directory = tmp_path_factory.mktemp("tracks")
    tracks = []
    for duration, frequency in [(15, 330), (12, 550), (20, 660)]:
        title = f"Tone {frequency} Hz"
        path = directory / f"{title}.mp3"
        subprocess.run(
            [
                str(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=44100",
                "-t", str(duration), "-c:a", "libmp3lame", str(path),
            ],
            check=True,
        )
        tracks.append(Track(path.name, title, "Test", duration, "youtube-audio-library"))
    return directory, tracks


@pytest.fixture
def cfg(tmp_path: Path, sample_tracks: tuple[Path, list[Track]]) -> Config:
    tracks_dir, _ = sample_tracks
    return Config(tracks_dir=tracks_dir, output_dir=tmp_path / "output")
