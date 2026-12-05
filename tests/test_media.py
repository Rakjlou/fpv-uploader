import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from fpv_uploader.config import Config
from fpv_uploader.errors import FpvError
from fpv_uploader.media import media_duration, natural_key, probe, resolve_binaries


def test_natural_key() -> None:
    assert sorted(["PICT10.AVI", "pict2.avi"], key=natural_key) == ["pict2.avi", "PICT10.AVI"]
    assert natural_key("PICT2.AVI") == natural_key("pict2.avi")


def test_resolve_binaries_prefers_path_and_falls_back_to_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ffmpeg_on_path = tmp_path / "ffmpeg.exe"
    config_ffmpeg = tmp_path / "other-ffmpeg.exe"
    config_ffprobe = tmp_path / "other-ffprobe.exe"
    config_ffmpeg.touch()
    config_ffprobe.touch()
    monkeypatch.setattr(shutil, "which", {"ffmpeg": str(ffmpeg_on_path)}.get)
    cfg = Config(ffmpeg_path=config_ffmpeg, ffprobe_path=config_ffprobe)

    assert resolve_binaries(cfg) == (ffmpeg_on_path, config_ffprobe)


@pytest.mark.parametrize("platform, install", [
    ("win32", "winget install --id Gyan.FFmpeg -e"),
    ("darwin", "brew install ffmpeg"),
])
def test_resolve_binaries_reports_missing_executable(
    monkeypatch: pytest.MonkeyPatch, platform: str, install: str
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: None)
    monkeypatch.setattr(sys, "platform", platform)
    with pytest.raises(FpvError, match=install):
        resolve_binaries(Config())


def test_probe_generated_video(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:
        pytest.skip("This test requires ffmpeg and ffprobe")

    path = tmp_path / "test video.avi"
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=64x48:rate=30",
            "-t",
            "1",
            "-c:v",
            "mjpeg",
            path,
        ],
        check=True,
    )
    info = probe(Path(ffprobe), path)

    assert media_duration(info) == pytest.approx(1)
    assert len(info["streams"]) == 1
    stream = info["streams"][0]
    assert stream["codec_name"] == "mjpeg"
    assert (stream["width"], stream["height"]) == (64, 48)


def test_probe_reports_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    error = subprocess.CalledProcessError(1, ["ffprobe"], stderr="unreadable media")

    def fail(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise error

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(FpvError, match="unreadable media"):
        probe(Path("ffprobe"), Path("bad.avi"))
