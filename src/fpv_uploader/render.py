import math
import os
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from .config import Config
from .errors import FpvError
from .media import count_video_packets, media_duration, probe
from .tracks import Track

class RenderError(FpvError):
    """Échec du rendu ou de la vérification du fichier monté."""


class FrameSource(Protocol):
    """Images brutes RGB des panneaux et géométrie de la toile (voir overlay.OverlayRenderer)."""

    n_frames: int
    fps: int
    size: tuple[int, int]        # toile complète
    video_box: tuple[int, int, int]  # x, largeur, hauteur de la vidéo sur la toile

    def render(self, k: int) -> bytes: ...


def build_filtergraph(n_tracks: int, duration: float, crossfade: float, fade_out: float) -> str:
    if n_tracks < 1:
        raise RenderError("Le rendu nécessite au moins un morceau.")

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
        # Le DVR perd environ 15 % des images (paquets AVI vides). La copie du flux
        # conserve les horodatages fiables et la durée exacte. Garder la cadence
        # d'origine, sans -r ni réencodage à cadence fixe.
        "-c:v", "copy", "-c:a", "aac", "-b:a", cfg.audio_bitrate,
        # La source ne stocke aucun SAR. En copie de flux, seul le conteneur MOV
        # porte le rapport 4:3 (SAR 16:15 et DAR 4:3 vérifiés en sortie).
        "-aspect", cfg.aspect, "-movflags", "+faststart",
        "-t", f"{duration:.6f}", "-f", "mov", str(output_part),
    ])
    return command


def build_overlay_command(
    ffmpeg: Path, source: Path, track_paths: list[Path], duration: float, cfg: Config, output_part: Path,
    frames: FrameSource,
) -> list[str]:
    """Vidéo mise à l'échelle sur la toile des panneaux, reçus en images brutes sur l'entrée standard."""
    width, height = frames.size
    x, video_w, video_h = frames.video_box
    command = [str(ffmpeg), "-nostdin", "-hide_banner", "-y", "-i", str(source)]
    for path in track_paths:
        command.extend(["-i", str(path)])
    pipe_index = len(track_paths) + 1
    command.extend([
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(frames.fps), "-i", "-",
    ])
    audio = build_filtergraph(len(track_paths), duration, cfg.crossfade_seconds, cfg.fade_out_seconds)
    video = (
        f"[0:v]fps={frames.fps},scale={video_w}:{video_h}:flags=lanczos,setsar=1[scaled];"
        f"[{pipe_index}:v][scaled]overlay={x}:0:shortest=1,format=yuv420p[vout]"
    )
    command.extend([
        "-filter_complex", f"{video};{audio}",
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", cfg.audio_bitrate, "-movflags", "+faststart",
        "-t", f"{duration:.6f}", "-f", "mov", str(output_part),
    ])
    return command


def _check_audio(audio: list[dict], duration: float) -> None:
    if len(audio) != 1 or audio[0].get("codec_name") != "aac":
        raise FpvError("Un seul flux audio aac est attendu.")
    try:
        audio_duration = float(audio[0]["duration"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FpvError("Durée du flux audio indisponible.") from exc
    if not round(abs(audio_duration - duration), 6) < 0.1:
        raise FpvError(f"Durée audio de {audio_duration:.6f} s, écart attendu inférieur à 0,1 s avec {duration:.6f} s.")


def _output_streams(ffprobe: Path, output: Path, codec: str, duration: float) -> dict:
    """Vérifie un seul flux vidéo du codec attendu et la piste audio ; renvoie le flux vidéo."""
    streams = probe(ffprobe, output).get("streams", [])
    video = [stream for stream in streams if stream.get("codec_type") == "video"]
    audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(video) != 1 or video[0].get("codec_name") != codec:
        raise FpvError(f"Un seul flux vidéo {codec} est attendu.")
    _check_audio(audio, duration)
    return video[0]


def _validate_overlay_output(ffprobe: Path, output: Path, duration: float, frames: FrameSource) -> None:
    video = _output_streams(ffprobe, output, "h264", duration)
    if (video.get("width"), video.get("height")) != frames.size:
        raise FpvError(f"Définition {video.get('width')}x{video.get('height')}, {frames.size[0]}x{frames.size[1]} attendu.")
    count = count_video_packets(ffprobe, output)
    expected = duration * frames.fps
    if abs(count - expected) > 2:
        raise FpvError(f"{count} images vidéo, environ {expected:.0f} attendues.")


def _validate_output(
    ffprobe: Path, output: Path, source_codec: str, duration: float, source_packets: int
) -> None:
    _output_streams(ffprobe, output, source_codec, duration)

    output_packets = count_video_packets(ffprobe, output)
    if output_packets != source_packets:
        raise FpvError(f"Nombre de paquets vidéo différent de la source ({output_packets}, attendu {source_packets}).")


def _run_with_frames(command: list[str], frames: FrameSource, progress: Callable[[int, int], None] | None) -> None:
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    stderr_chunks: list[bytes] = []
    reader = threading.Thread(target=lambda: stderr_chunks.append(proc.stderr.read()), daemon=True)
    reader.start()
    try:
        for k in range(frames.n_frames):
            try:
                proc.stdin.write(frames.render(k))
            except OSError:
                break  # ffmpeg s'est arrêté : son code de sortie et le contrôle du rendu disent pourquoi
            if progress is not None:
                progress(k + 1, frames.n_frames)
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        code = proc.wait()
        reader.join()
    stderr = b"".join(stderr_chunks).decode("utf-8", "replace")
    if code != 0:
        raise subprocess.CalledProcessError(code, command, stderr=stderr)


def render_video(
    ffmpeg: Path,
    ffprobe: Path,
    source: Path,
    tracks: list[Track],
    cfg: Config,
    *,
    overlay: FrameSource | None = None,
    name: str | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Monte la vidéo avec sa bande-son. Sans overlay, le flux vidéo est copié tel quel ; avec, il est
    réencodé en H.264 1920x1080 avec les panneaux de télémétrie."""
    try:
        source_info = probe(ffprobe, source)
        source_packets = count_video_packets(ffprobe, source) if overlay is None else 0
    except FpvError as exc:
        raise RenderError(f"Impossible d'analyser la source {source} : {exc}") from exc

    try:
        duration = media_duration(source_info)
    except (KeyError, TypeError, ValueError) as exc:
        raise RenderError(f"Durée de la source indisponible pour {source}.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise RenderError(f"Durée de la source invalide pour {source}.")

    source_codec = next(
        (stream.get("codec_name") for stream in source_info.get("streams", []) if stream.get("codec_type") == "video"),
        None,
    )
    if not source_codec:
        raise RenderError(f"Codec du premier flux vidéo indisponible pour {source}.")

    output = cfg.output_dir / f"{name or source.stem}.mov"
    output_part = output.with_suffix(".mov.part")
    track_paths = [track.path(cfg) for track in tracks]
    try:
        cfg.output_dir.mkdir(parents=True, exist_ok=True)
        if overlay is None:
            command = build_command(ffmpeg, source, track_paths, duration, cfg, output_part)
            subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", check=True)
        else:
            command = build_overlay_command(ffmpeg, source, track_paths, duration, cfg, output_part, overlay)
            _run_with_frames(command, overlay, progress)
        os.replace(output_part, output)
    except subprocess.CalledProcessError as exc:
        output_part.unlink(missing_ok=True)
        stderr = "\n".join((exc.stderr or "").splitlines()[-20:])
        raise RenderError(f"ffmpeg a échoué pour {source} (code {exc.returncode}).\n{stderr}") from exc
    except OSError as exc:
        output_part.unlink(missing_ok=True)
        raise RenderError(f"Impossible de rendre {source} vers {output} : {exc}") from exc

    try:
        if overlay is None:
            _validate_output(ffprobe, output, source_codec, duration, source_packets)
        else:
            _validate_overlay_output(ffprobe, output, duration, overlay)
    except FpvError as exc:
        output.unlink(missing_ok=True)
        raise RenderError(f"Contrôle du rendu {output} : {exc}") from exc
    return output
