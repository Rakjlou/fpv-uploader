import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest

from fpv_uploader.config import Config
from fpv_uploader.media import count_video_packets, media_duration, probe
from fpv_uploader.overlay import FPS, H, PANEL, OverlayRenderer
from fpv_uploader.render import (
    AMBIENT_FILTER, RenderError, build_command, build_filtergraph, build_overlay_command, render_video,
)
from fpv_uploader.tracks import Track
from fpv_uploader.trim import Timeline


@dataclass
class PanelFrames:
    size: tuple[int, int] = OverlayRenderer.size
    video_box: tuple[int, int, int] = OverlayRenderer.video_box

    ambient: bool = False
    fps: int = FPS
    n_frames: int = 0
    frame: bytes = b""
    timeline: Timeline | None = None

    def render(self, k: int) -> bytes:
        return self.frame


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


def test_build_overlay_command_with_opaque_canvas() -> None:
    ffmpeg = Path("ffmpeg.exe")
    source = Path("test video.avi")
    track = Path("test track.mp3")
    output = Path("test video.mov.part")
    cfg = Config(audio_bitrate="160k")

    assert build_overlay_command(ffmpeg, source, [track], 40, cfg, output, PanelFrames()) == [
        str(ffmpeg), "-nostdin", "-hide_banner", "-y",
        "-i", str(source), "-i", str(track),
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1920x1080", "-r", "30", "-i", "-",
        "-filter_complex",
        "[0:v]fps=30,scale=1440:1080:flags=lanczos,setsar=1[scaled];"
        "[2:v][scaled]overlay=240:0:shortest=1,format=yuv420p[vout];"
        "[1:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a1];"
        "[a1]atrim=duration=40.000000,afade=t=out:st=37.000000:d=3.000000[aout]",
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
        "-t", "40.000000", "-f", "mov", str(output),
    ]


def test_build_overlay_command_with_ambient_panels() -> None:
    command = build_overlay_command(
        Path("ffmpeg.exe"), Path("test video.avi"), [Path("test track.mp3")], 40, Config(),
        Path("test video.mov.part"), PanelFrames(ambient=True),
    )
    pipe = command.index("-pix_fmt")
    assert command[pipe:pipe + 4] == ["-pix_fmt", "rgba", "-s", "480x1080"]
    graph = command[command.index("-filter_complex") + 1]
    assert graph.count("overlay=alpha=premultiplied:format=rgb") == 1
    assert graph.count(AMBIENT_FILTER) == 2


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


def test_render_video_with_ambient_panels(
    ffmpeg_binaries: tuple[Path, Path], sample_video: Path, sample_tracks: tuple[Path, list[Track]], cfg: Config
) -> None:
    ffmpeg, ffprobe = ffmpeg_binaries
    _, tracks = sample_tracks
    # A low frame rate keeps the 40-second sample cheap to encode at full resolution.
    frame = bytes((64, 16, 8, 128)) * (2 * PANEL * H)
    duration = media_duration(probe(ffprobe, sample_video))
    panels = PanelFrames(ambient=True, fps=1, n_frames=round(duration), frame=frame)
    output = render_video(ffmpeg, ffprobe, sample_video, [*tracks, tracks[0]], cfg, overlay=panels)

    video = next(stream for stream in probe(ffprobe, output)["streams"] if stream["codec_type"] == "video")
    assert video["codec_name"] == "h264"
    assert (video["width"], video["height"]) == (1920, 1080)


@pytest.mark.parametrize("ambient", [False, True])
def test_render_cuts_keep_picture_and_audio_on_output_grid(
    ambient: bool, ffmpeg_binaries: tuple[Path, Path], sample_tracks: tuple[Path, list[Track]],
    cfg: Config, tmp_path: Path,
) -> None:
    ffmpeg, ffprobe = ffmpeg_binaries
    _, tracks = sample_tracks
    source = tmp_path / "ramp.avi"
    # Encode a unique luma value per source frame so a dropped, duplicated or shifted frame shows up.
    subprocess.run(
        [
            str(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
            "-i", f"nullsrc=s=64x48:r={FPS}:d=3,geq=lum='16+2*N':cb=128:cr=128",
            "-c:v", "ffv1", str(source),
        ],
        check=True,
    )
    timeline = Timeline(((9, 24), (61, 79)), 3 * FPS, FPS)
    frame = bytes((64, 16, 8, 128)) * (32 * 48) if ambient else bytes(96 * 48 * 3)
    panels = PanelFrames(
        size=(96, 48), video_box=(16, 64, 48), ambient=ambient, n_frames=timeline.n_output,
        frame=frame, timeline=timeline,
    )
    output = render_video(ffmpeg, ffprobe, source, tracks[:1], cfg, overlay=panels)

    video, audio = probe(ffprobe, output)["streams"]
    assert video["avg_frame_rate"] == f"{FPS}/1"
    assert count_video_packets(ffprobe, output) == timeline.n_output
    assert float(video["duration"]) == pytest.approx(timeline.duration, abs=0.001)
    assert float(audio["duration"]) == pytest.approx(timeline.duration, abs=0.03)

    pixels = subprocess.run(
        [
            str(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(output),
            "-vf", "crop=2:2:48:24,extractplanes=y", "-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1",
        ],
        capture_output=True, check=True,
    ).stdout
    luma = np.frombuffer(pixels, dtype=np.uint8).reshape(-1, 4).mean(axis=1)
    np.testing.assert_allclose(luma, 16 + 2 * timeline.source_frames(), rtol=0, atol=1)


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
