import math
import os
import subprocess
from pathlib import Path

from .config import Config
from .errors import FpvError
from .media import count_video_packets, media_duration, probe
from .tracks import Track


class RenderError(FpvError):
    """Échec du rendu ou de la vérification du fichier monté."""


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
        "-c:v", "copy", "-c:a", "aac", "-b:a", cfg.audio_bitrate,
        "-aspect", cfg.aspect, "-movflags", "+faststart",
        "-t", f"{duration:.6f}", "-f", "mov", str(output_part),
    ])
    return command


def _validate_output(
    ffprobe: Path, output: Path, source_codec: str, duration: float, source_packets: int
) -> None:
    streams = probe(ffprobe, output).get("streams", [])
    video = [stream for stream in streams if stream.get("codec_type") == "video"]
    audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(video) != 1 or video[0].get("codec_name") != source_codec:
        raise FpvError(f"Un seul flux vidéo {source_codec} est attendu.")
    if len(audio) != 1 or audio[0].get("codec_name") != "aac":
        raise FpvError("Un seul flux audio aac est attendu.")
    try:
        audio_duration = float(audio[0]["duration"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FpvError("Durée du flux audio indisponible.") from exc
    if not round(abs(audio_duration - duration), 6) < 0.1:
        raise FpvError(f"Durée audio de {audio_duration:.6f} s, écart attendu inférieur à 0,1 s avec {duration:.6f} s.")

    output_packets = count_video_packets(ffprobe, output)
    if output_packets != source_packets:
        raise FpvError(f"Nombre de paquets vidéo différent de la source ({output_packets}, attendu {source_packets}).")


def render_video(ffmpeg: Path, ffprobe: Path, source: Path, tracks: list[Track], cfg: Config) -> Path:
    try:
        source_info = probe(ffprobe, source)
        source_packets = count_video_packets(ffprobe, source)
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

    output = cfg.output_dir / f"{source.stem}.mov"
    output_part = output.with_suffix(".mov.part")
    command = build_command(ffmpeg, source, [track.path(cfg) for track in tracks], duration, cfg, output_part)
    try:
        cfg.output_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", check=True)
        os.replace(output_part, output)
    except subprocess.CalledProcessError as exc:
        output_part.unlink(missing_ok=True)
        stderr = "\n".join((exc.stderr or "").splitlines()[-20:])
        raise RenderError(f"ffmpeg a échoué pour {source} (code {exc.returncode}).\n{stderr}") from exc
    except OSError as exc:
        output_part.unlink(missing_ok=True)
        raise RenderError(f"Impossible de rendre {source} vers {output} : {exc}") from exc

    try:
        _validate_output(ffprobe, output, source_codec, duration, source_packets)
    except FpvError as exc:
        output.unlink(missing_ok=True)
        raise RenderError(f"Contrôle du rendu {output} : {exc}") from exc
    return output
