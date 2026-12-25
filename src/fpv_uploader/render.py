"""Render MOV files and verify their video and audio before returning them."""

import math
import os
import subprocess
import threading
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from .config import Config
from .console import JobObserver
from .errors import FpvError
from .media import count_video_packets, media_duration, probe
from .tracks import Track

if TYPE_CHECKING:
    from .trim import Timeline

# Ambient backdrop of the osd panels: the mirrored video edges, blurred, black and white and dark.
AMBIENT_BLUR_PX = 28  # Gaussian sigma in output pixels.
AMBIENT_GAIN = 0.16  # Brightness factor.
LUMA = (0.299, 0.587, 0.114)  # Rec.601 luma weights for RGB.
# gblur does not take packed RGB, so blur first, then mix every channel to gain x luma in one 3x3 matrix.
AMBIENT_FILTER = f"gblur=sigma={AMBIENT_BLUR_PX},format=rgb24,colorchannelmixer=" + ":".join(
    f"{out}{channel}={AMBIENT_GAIN * weight:.5f}" for out in "rgb" for channel, weight in zip("rgb", LUMA)
)


class RenderError(FpvError):
    """Rendering or verification of the rendered file failed."""


class FrameSource(Protocol):
    """Raw overlay frames and canvas geometry (see overlay.OverlayRenderer).

    Without ambient, each frame is opaque RGB covering the whole canvas. With ambient, each frame is the two
    side panels side by side (2 * video_box[0] wide), premultiplied RGBA with alpha >= 1, composited over a
    dark, blurred, black-and-white mirror of the video edges.
    """

    n_frames: int
    fps: int
    size: tuple[int, int]        # full canvas
    video_box: tuple[int, int, int]  # x position, width, and height of the video on the canvas
    ambient: bool
    timeline: "Timeline | None"

    def render(self, k: int) -> bytes: ...


def build_filtergraph(n_tracks: int, duration: float, crossfade: float, fade_out: float) -> str:
    if n_tracks < 1:
        raise RenderError("Rendering requires at least one track.")

    audio_labels = [f"[a{i}]" for i in range(1, n_tracks + 1)]
    filters = [
        f"[{i}:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo{label}"
        for i, label in enumerate(audio_labels, start=1)
    ]
    current = audio_labels[0]
    if n_tracks > 1 and crossfade == 0:
        current = "[joined]"
        filters.append(f"{''.join(audio_labels)}concat=n={n_tracks}:v=0:a=1{current}")
    elif n_tracks > 1:
        for i, label in enumerate(audio_labels[1:], start=1):
            output = f"[x{i}]"
            filters.append(f"{current}{label}acrossfade=d={crossfade:.6f}:c1=tri:c2=tri{output}")
            current = output

    final_filter = f"{current}atrim=duration={duration:.6f}"
    fade = min(fade_out, duration / 2)
    if fade > 0:
        final_filter += f",afade=t=out:st={duration - fade:.6f}:d={fade:.6f}"
    filters.append(f"{final_filter}[aout]")
    return ";".join(filters)


def build_command(
    ffmpeg: Path, source: Path, track_paths: list[Path], duration: float, cfg: Config, output_part: Path
) -> list[str]:
    command = [str(ffmpeg), "-nostdin", "-hide_banner", "-y", "-i", str(source)]
    for path in track_paths:
        command.extend(["-i", str(path)])

    filters = build_filtergraph(len(track_paths), duration, cfg.crossfade_seconds, cfg.fade_out_seconds)
    command.extend([
        "-filter_complex", filters,
        "-map", "0:v:0", "-map", "[aout]",
        # The DVR drops about 15% of frames, leaving empty AVI packets. Stream copying
        # preserves reliable timestamps and the exact duration. Keep the original frame
        # timing by avoiding -r and fixed-frame-rate re-encoding.
        "-c:v", "copy", "-c:a", "aac", "-b:a", cfg.audio_bitrate,
        # The source stores no SAR. With stream copying, only the MOV container
        # carries the 4:3 aspect ratio (SAR of 16:15 and DAR of 4:3 verified in the output).
        "-aspect", cfg.aspect, "-movflags", "+faststart",
        "-t", f"{duration:.6f}", "-f", "mov", str(output_part),
    ])
    return command


def build_overlay_command(
    ffmpeg: Path, source: Path, track_paths: list[Path], duration: float, cfg: Config, output_part: Path,
    frames: FrameSource,
) -> list[str]:
    """Scale the video onto the panel canvas, with raw panel frames supplied on standard input."""
    width, height = frames.size
    x, video_w, video_h = frames.video_box
    command = [str(ffmpeg), "-nostdin", "-hide_banner", "-y", "-i", str(source)]
    for path in track_paths:
        command.extend(["-i", str(path)])
    pipe_index = len(track_paths) + 1
    fps = frames.fps
    timing = f"fps={fps}"
    if frames.timeline is not None:
        selection = "+".join(f"between(n,{a},{b - 1})" for a, b in frames.timeline.keep)
        # Start at zero to match the overlay's source grid. Restore the frame rate
        # after select, which clears it, before scaling or composing either panel style.
        timing = f"fps=fps={fps}:start_time=0,select='{selection}',setpts=N/({fps}*TB),fps={fps}"
    scaled = f"[0:v]{timing},scale={video_w}:{video_h}:flags=lanczos,setsar=1"
    if not frames.ambient:
        pixel_format = "rgb24"
        pipe_width = width
        video = f"{scaled}[scaled];[{pipe_index}:v][scaled]overlay={x}:0:shortest=1,format=yuv420p[vout]"
    else:
        pixel_format = "rgba"
        pipe_width = 2 * x
        # Blur each edge strip on its own so the two never bleed into each other, then blend both panels at once.
        # Verified on ffmpeg 7.0 with a 4x4 RGBA test: the premultiplied blend with format=rgb computes exactly
        # top + bottom * (1 - alpha/255), while format=gbrp and yuv444 gave wrong values.
        # The middle video never goes through the RGB blend, only through the final stack.
        video = (
            f"{scaled},split=3[mid][l0][r0];"
            f"[l0]crop={x}:{height}:0:0,hflip,{AMBIENT_FILTER}[lb];"
            f"[r0]crop={x}:{height}:{video_w - x}:0,hflip,{AMBIENT_FILTER}[rb];"
            f"[lb][rb]hstack[backdrop];"
            f"[backdrop][{pipe_index}:v]overlay=alpha=premultiplied:format=rgb:shortest=1,format=yuv420p,split[p1][p2];"
            f"[p1]crop={x}:{height}:0:0[L];[p2]crop={x}:{height}:{x}:0[R];"
            "[mid]format=yuv420p[M];[L][M][R]hstack=inputs=3:shortest=1[vout]"
        )
    command.extend([
        "-f", "rawvideo", "-pix_fmt", pixel_format, "-s", f"{pipe_width}x{height}", "-r", str(frames.fps), "-i", "-",
    ])
    audio = build_filtergraph(len(track_paths), duration, cfg.crossfade_seconds, cfg.fade_out_seconds)
    command.extend([
        "-filter_complex", f"{video};{audio}",
        "-map", "[vout]", "-map", "[aout]",
        # Encoding was the bottleneck on a real 30 s DVR flight clip on an Apple M4. veryfast was ~2.3x faster than fast
        # (2.9x vs 1.3x realtime), with nearly identical SSIM (0.989 vs 0.991) and similar file size. YouTube re-encodes uploads anyway.
        # libx264 keeps the command portable across platforms and the output deterministic on a given machine.
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", cfg.audio_bitrate, "-movflags", "+faststart",
        "-t", f"{duration:.6f}", "-f", "mov", str(output_part),
    ])
    return command


def _check_audio(audio: list[dict], duration: float) -> None:
    if len(audio) != 1 or audio[0].get("codec_name") != "aac":
        raise FpvError("Expected exactly one AAC audio stream.")
    try:
        audio_duration = float(audio[0]["duration"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FpvError("Audio stream duration is unavailable.") from exc
    if not round(abs(audio_duration - duration), 6) < 0.1:
        raise FpvError(f"Audio duration is {audio_duration:.6f} s and must differ from {duration:.6f} s by less than 0.1 s.")


def _output_streams(ffprobe: Path, output: Path, codec: str, duration: float) -> dict:
    """Verify that there is one video stream with the expected codec and check the audio. Return the video stream."""
    streams = probe(ffprobe, output).get("streams", [])
    video = [stream for stream in streams if stream.get("codec_type") == "video"]
    audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(video) != 1 or video[0].get("codec_name") != codec:
        raise FpvError(f"Expected exactly one {codec} video stream.")
    _check_audio(audio, duration)
    return video[0]


def _validate_overlay_output(ffprobe: Path, output: Path, duration: float, frames: FrameSource) -> None:
    video = _output_streams(ffprobe, output, "h264", duration)
    if (video.get("width"), video.get("height")) != frames.size:
        raise FpvError(f"Got {video.get('width')}x{video.get('height')} resolution, expected {frames.size[0]}x{frames.size[1]}.")
    count = count_video_packets(ffprobe, output)
    expected = duration * frames.fps
    if abs(count - expected) > 2:
        raise FpvError(f"Got {count} video frame(s), expected about {expected:.0f}.")


def _validate_output(
    ffprobe: Path, output: Path, source_codec: str, duration: float, source_packets: int
) -> None:
    _output_streams(ffprobe, output, source_codec, duration)

    output_packets = count_video_packets(ffprobe, output)
    if output_packets != source_packets:
        raise FpvError(
            f"Video packet count differs from the source (got {output_packets} packet(s), expected {source_packets})."
        )


def _run_with_frames(command: list[str], source: Path, frames: FrameSource, observer: JobObserver) -> None:
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    stderr_chunks: list[bytes] = []
    reader = threading.Thread(target=lambda: stderr_chunks.append(proc.stderr.read()), daemon=True)
    reader.start()
    try:
        for k in range(frames.n_frames):
            try:
                proc.stdin.write(frames.render(k))
            except OSError:
                break  # ffmpeg stopped. Check its exit code and the rendered file to find out why.
            observer.check()
            observer.progress(k + 1, frames.n_frames)
            if observer.wants_preview:
                observer.preview(source, k / frames.fps, frames)
    except BaseException:
        proc.kill()
        raise
    finally:
        with suppress(OSError):
            proc.stdin.close()
        code = proc.wait()
        reader.join()
        proc.stderr.close()
    stderr = b"".join(stderr_chunks).decode("utf-8", "replace")
    if code != 0:
        raise subprocess.CalledProcessError(code, command, stderr=stderr)


def render_path(cfg: Config, name: str) -> Path:
    return cfg.output_dir / f"{name}.mov"


def _run_copy(command: list[str], source: Path, duration: float, observer: JobObserver) -> None:
    # A stream copy has no frame callback. Sample ffmpeg's progress pipe only for the TUI.
    output = subprocess.DEVNULL
    if observer.wants_preview:
        command = [command[0], "-progress", "pipe:1", "-nostats", *command[1:]]
        output = subprocess.PIPE
        observer.preview(source, 0)
    last = 0
    with subprocess.Popen(command, stdout=output, stderr=subprocess.PIPE,
                          encoding="utf-8", errors="replace") as proc:
        try:
            while True:
                observer.check()
                try:
                    _, stderr = proc.communicate(timeout=0.1)
                    break
                except subprocess.TimeoutExpired as pending:
                    # TimeoutExpired carries the accumulated bytes, possibly ending mid-line.
                    value, newline, _ = (pending.output or b"").rpartition(b"out_time_us=")[2].partition(b"\n")
                    if newline and value.strip().isdigit() and (position := int(value)) > last:
                        last = position
                        observer.progress(position, round(duration * 1_000_000))
                        observer.preview(source, position / 1_000_000)
        except BaseException:
            proc.kill()
            raise
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, command, stderr=stderr)


def render_video(
    ffmpeg: Path,
    ffprobe: Path,
    source: Path,
    tracks: list[Track],
    cfg: Config,
    *,
    overlay: FrameSource | None = None,
    name: str | None = None,
    observer: JobObserver = JobObserver(),
) -> Path:
    """Render the video with its soundtrack. Copy the video stream as is when there is no overlay.
    With an overlay, re-encode it as 1920x1080 H.264 with the telemetry panels."""
    observer.check()
    try:
        source_info = probe(ffprobe, source)
        source_packets = count_video_packets(ffprobe, source) if overlay is None else 0
    except FpvError as exc:
        raise RenderError(f"Cannot analyze source {source}: {exc}") from exc

    try:
        duration = media_duration(source_info)
    except (KeyError, TypeError, ValueError) as exc:
        raise RenderError(f"Source duration is unavailable for {source}.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise RenderError(f"Invalid source duration for {source}.")

    source_codec = next(
        (stream.get("codec_name") for stream in source_info.get("streams", []) if stream.get("codec_type") == "video"),
        None,
    )
    if not source_codec:
        raise RenderError(f"Cannot determine the codec of the first video stream in {source}.")

    if overlay is not None and overlay.timeline is not None:
        duration = overlay.timeline.duration

    output = render_path(cfg, name or source.stem)
    output_part = output.with_suffix(".mov.part")
    track_paths = [track.path(cfg) for track in tracks]
    try:
        cfg.output_dir.mkdir(parents=True, exist_ok=True)
        if overlay is None:
            command = build_command(ffmpeg, source, track_paths, duration, cfg, output_part)
            _run_copy(command, source, duration, observer)
        else:
            command = build_overlay_command(ffmpeg, source, track_paths, duration, cfg, output_part, overlay)
            _run_with_frames(command, source, overlay, observer)
        observer.check()
        observer.stage("VERIFY")
        # Verify the staged file so cancellation does not leave an incomplete final MOV.
        try:
            if overlay is None:
                _validate_output(ffprobe, output_part, source_codec, duration, source_packets)
            else:
                _validate_overlay_output(ffprobe, output_part, duration, overlay)
        except FpvError as exc:
            raise RenderError(f"Verification failed for rendered video {output}: {exc}") from exc
        observer.check()
        os.replace(output_part, output)
    except subprocess.CalledProcessError as exc:
        stderr = "\n".join((exc.stderr or "").splitlines()[-20:])
        raise RenderError(f"ffmpeg failed for {source} (exit code {exc.returncode}).\n{stderr}") from exc
    except OSError as exc:
        raise RenderError(f"Cannot render {source} to {output}: {exc}") from exc
    finally:
        output_part.unlink(missing_ok=True)

    return output
