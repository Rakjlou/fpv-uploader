import re
import subprocess
from pathlib import Path

import pytest

from fpv_uploader.config import Config
from fpv_uploader.media import count_video_packets, media_duration, probe
from fpv_uploader.render import RenderError, build_command, build_filtergraph, render_video
from fpv_uploader.tracks import Track


@pytest.mark.parametrize(
    ("n_tracks", "duration", "crossfade", "fade_out", "expected"),
    [
        (1, 40, 5, 3, "[a1]atrim=duration=40.000000,afade=t=out:st=37.000000:d=3.000000[aout]"),
        (
            3, 40, 5, 3,
            "[a1][a2]acrossfade=d=5.000000:c1=tri:c2=tri[x1];"
            "[x1][a3]acrossfade=d=5.000000:c1=tri:c2=tri[x2];"
            "[x2]atrim=duration=40.000000,afade=t=out:st=37.000000:d=3.000000[aout]",
        ),
        (
            3, 40, 0, 3,
            "[a1][a2][a3]concat=n=3:v=0:a=1[joined];"
            "[joined]atrim=duration=40.000000,afade=t=out:st=37.000000:d=3.000000[aout]",
        ),
        (1, 4, 5, 3, "[a1]atrim=duration=4.000000,afade=t=out:st=2.000000:d=2.000000[aout]"),
        (1, 40, 5, 0, "[a1]atrim=duration=40.000000[aout]"),
    ],
)
def test_build_filtergraph(n_tracks: int, duration: float, crossfade: float, fade_out: float, expected: str) -> None:
    inputs = [
        f"[{i}:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a{i}]"
        for i in range(1, n_tracks + 1)
    ]
    assert build_filtergraph(n_tracks, duration, crossfade, fade_out) == ";".join([*inputs, expected])


def test_build_command() -> None:
    ffmpeg = Path("ffmpeg.exe")
    source = Path("test video.avi")
    track = Path("test track.mp3")
    output = Path("test video.mov.part")
    cfg = Config(audio_bitrate="160k", aspect="16:9")

    assert build_command(ffmpeg, source, [track], 40, cfg, output) == [
        str(ffmpeg), "-nostdin", "-hide_banner", "-y",
        "-i", str(source), "-i", str(track),
        "-filter_complex", build_filtergraph(1, 40, cfg.crossfade_seconds, cfg.fade_out_seconds),
        "-map", "0:v:0", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
        "-aspect", "16:9", "-movflags", "+faststart",
        "-t", "40.000000", "-f", "mov", str(output),
    ]


def test_render_video(
    ffmpeg_binaries: tuple[Path, Path], sample_video: Path, sample_tracks: tuple[Path, list[Track]], cfg: Config
) -> None:
    ffmpeg, ffprobe = ffmpeg_binaries
    _, tracks = sample_tracks
    output = render_video(ffmpeg, ffprobe, sample_video, [*tracks, tracks[0]], cfg)

    assert output == cfg.output_dir / f"{sample_video.stem}.mov"
    assert output.is_file()
    assert not list(cfg.output_dir.glob("*.part"))
    info = probe(ffprobe, output)
    video, audio = info["streams"]
    assert video["codec_name"] == "mjpeg"
    assert video["display_aspect_ratio"] == "4:3"
    assert count_video_packets(ffprobe, output) == count_video_packets(ffprobe, sample_video)
    assert audio["codec_name"] == "aac"
    assert int(audio["sample_rate"]) == 48000
    assert audio["channels"] == 2
    assert float(audio["duration"]) == pytest.approx(40, abs=0.1)
    assert media_duration(info) == pytest.approx(40, abs=0.1)

    result = subprocess.run(
        [
            str(ffmpeg), "-nostdin", "-hide_banner", "-i", str(output), "-vn",
            "-af", "silencedetect=noise=-50dB:d=0.5", "-f", "null", "-",
        ],
        capture_output=True, encoding="utf-8", errors="replace", check=True,
    )
    duration = media_duration(probe(ffprobe, sample_video))
    fade_start = duration - min(cfg.fade_out_seconds, duration / 2)
    for start in re.findall(r"silence_start:\s*(\S+)", result.stderr):
        assert float(start) >= fade_start, result.stderr


def test_ffmpeg_failure_removes_partial_output(
    ffmpeg_binaries: tuple[Path, Path], sample_video: Path, cfg: Config
) -> None:
    ffmpeg, ffprobe = ffmpeg_binaries
    missing_track = Track("missing.mp3", "Missing", "Test", 60, "youtube-audio-library")
    cfg.output_dir.mkdir()
    (cfg.output_dir / f"{sample_video.stem}.mov.part").touch()

    with pytest.raises(RenderError, match=r"(?s)ffmpeg failed.*missing\.mp3"):
        render_video(ffmpeg, ffprobe, sample_video, [missing_track], cfg)

    assert not list(cfg.output_dir.iterdir())


def test_failed_output_check_removes_movie(
    ffmpeg_binaries: tuple[Path, Path], sample_video: Path, sample_tracks: tuple[Path, list[Track]], cfg: Config
) -> None:
    ffmpeg, ffprobe = ffmpeg_binaries
    _, tracks = sample_tracks

    with pytest.raises(RenderError, match="Audio duration"):
        render_video(ffmpeg, ffprobe, sample_video, tracks[:1], cfg)

    assert not list(cfg.output_dir.iterdir())
