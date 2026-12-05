"""Import d'un vol : vidéo de la carte SD du DVR + journaux blackbox du drone, dans un nouveau dossier de vol.

Rien n'est effacé tant que les copies n'ont pas été vérifiées. Ensuite, sauf --keep, la vidéo est supprimée de
la carte SD et la flash blackbox du drone est effacée, pour que le prochain vol reparte de zéro.
"""
import hashlib
import os
import string
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from .blackbox import BlackboxError, decode_file
from .config import Config
from .console import ProgressFn
from .errors import FpvError
from .media import natural_key
from .msp import Msp, MspError, find_flight_controller
from .state import file_sha256

COPY_CHUNK = 4 * 1024 * 1024
DRIVE_REMOVABLE = 2


def _removable_roots() -> list[Path]:
    if sys.platform != "win32":
        return []
    import ctypes

    roots = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        if ctypes.windll.kernel32.GetDriveTypeW(root) == DRIVE_REMOVABLE:
            roots.append(Path(root))
    return roots


def find_dvr_videos(cfg: Config, card: Path | None = None) -> tuple[Path, list[Path]]:
    """Carte SD du DVR : le volume amovible qui contient un dossier DCIM avec des vidéos."""
    extensions = {extension.casefold() for extension in cfg.video_extensions}
    roots = [card] if card is not None else _removable_roots()
    found = []
    for root in roots:
        dcim = root / "DCIM"
        try:
            if not dcim.is_dir():
                continue
            videos = sorted((p for p in dcim.rglob("*") if p.is_file() and p.suffix.casefold() in extensions),
                            key=lambda p: natural_key(str(p.relative_to(root))))
        except OSError:
            continue
        found.append((root, videos))
    if card is not None and not found:
        raise FpvError(f"Pas de dossier DCIM sur {card}.")
    if not found:
        raise FpvError("Aucune carte SD de DVR détectée (volume amovible avec un dossier DCIM).")
    if len(found) > 1:
        raise FpvError("Plusieurs cartes SD détectées : " + ", ".join(str(r) for r, _ in found) + ". Précisez --sd.")
    return found[0]


def _copy_verified(source: Path, destination: Path, progress: ProgressFn | None) -> None:
    """Copie en calculant le SHA-256 des octets lus, puis relit la copie pour le comparer."""
    part = destination.with_name(destination.name + ".part")
    total = source.stat().st_size
    digest = hashlib.sha256()
    done = 0
    try:
        with source.open("rb") as src, part.open("wb") as dst:
            while chunk := src.read(COPY_CHUNK):
                dst.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress is not None:
                    progress(done, total)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(part, destination)
    except OSError as exc:
        part.unlink(missing_ok=True)
        raise FpvError(f"Copie de {source} impossible : {exc}") from exc
    if done != total or file_sha256(destination) != digest.hexdigest():
        raise FpvError(f"La copie de {source} ne correspond pas à l'original : rien n'a été effacé.")


def _download_logs(msp: Msp, destination: Path, out: Callable[[str], None], progress: ProgressFn | None) -> int:
    summary = msp.flash_summary()
    if not summary.supported:
        raise FpvError("Ce drone n'a pas de flash blackbox.")
    if not summary.ready:
        raise FpvError("La flash blackbox n'est pas prête (effacement en cours ?).")
    out(f"    flash : {summary.used / 1e6:.2f} Mo utilisés sur {summary.total / 1e6:.0f} Mo")
    if summary.used == 0:
        return 0
    data = msp.download_flash(summary.used, progress)
    # contrôles : taille stable, début et fin relus, décodage complet sans trame corrompue
    if msp.flash_summary().used != summary.used:
        raise FpvError("La flash blackbox a changé pendant le téléchargement.")
    tail = max(0, len(data) - 4096)
    if msp.read_flash(0, len(data[:4096])) != data[:4096] or msp.read_flash(tail, len(data) - tail) != data[tail:]:
        raise FpvError("Relecture de la flash différente du téléchargement.")
    part = destination.with_name(destination.name + ".part")
    part.write_bytes(data)
    os.replace(part, destination)
    if destination.read_bytes() != data:
        raise FpvError(f"Écriture de {destination} incorrecte.")
    try:
        logs = decode_file(destination)
    except BlackboxError as exc:
        raise FpvError(f"Journaux blackbox téléchargés illisibles : {exc}") from exc
    corrupt = sum(log.corrupt_frames for log in logs)
    if corrupt:
        raise FpvError(f"{corrupt} trame(s) blackbox corrompue(s) : rien n'a été effacé.")
    duration = sum((log.main[-1, 1] - log.main[0, 1]) / 1e6 for log in logs)
    out(f"    {len(logs)} journal(aux), {duration:.0f} s de vol, décodage vérifié")
    return len(logs)


def run_import(
    cfg: Config,
    *,
    keep: bool = False,
    port: str | None = None,
    card: Path | None = None,
    out: Callable[[str], None] = print,
    progress: Callable[[str, str], ProgressFn] | None = None,
) -> Path:
    out("Recherche du drone et de la carte SD")
    msp, identity = find_flight_controller(port)
    with msp:
        out(f"    drone : {identity} sur {msp.port}")
        root, videos = find_dvr_videos(cfg, card)
        out(f"    carte SD : {root} ({len(videos)} vidéo(s))")
        if len(videos) > 1:
            raise FpvError(
                "La carte SD contient plusieurs vidéos : un dossier de vol ne doit en contenir qu'une. "
                "Importez-les à la main. Rien n'a été copié ni effacé.")

        folder = cfg.videos_dir / f"vol_{datetime.now():%Y-%m-%d_%H%M%S}"
        try:
            folder.mkdir(parents=True)
        except OSError as exc:
            raise FpvError(f"Impossible de créer {folder} : {exc}") from exc
        out(f"Dossier de vol : {folder}")

        out("Téléchargement de la blackbox (USB, environ 90 Ko/s)")
        n_logs = _download_logs(msp, folder / "blackbox.bbl", out,
                                progress("Blackbox", "o") if progress else None)
        if n_logs == 0 and not videos:
            folder.rmdir()
            raise FpvError("Ni vidéo sur la carte SD ni journal blackbox sur le drone : rien à importer.")
        if n_logs and not videos:
            raise FpvError(f"Journaux blackbox enregistrés dans {folder}, mais aucune vidéo sur la carte SD. "
                           "Rien n'a été effacé.")

        if videos:
            video = videos[0]
            size = video.stat().st_size
            out(f"Copie de la vidéo {video.name} ({size / 1e6:.0f} Mo)")
            _copy_verified(video, folder / video.name, progress("Vidéo", "o") if progress else None)
            out("    copie vérifiée (SHA-256)")

        if keep:
            out("--keep : la carte SD et la flash du drone sont conservées.")
            return folder

        out("Préparation du prochain vol")
        if videos:
            try:
                videos[0].unlink()
            except OSError as exc:
                raise FpvError(f"Impossible de supprimer {videos[0]} de la carte SD : {exc}") from exc
            out(f"    {videos[0].name} supprimée de la carte SD")
        if n_logs:
            out("    effacement de la flash blackbox (le drone ne répond plus pendant quelques secondes)")
            try:
                msp.erase_flash(tick=lambda s: out(f"    ... {s:.0f} s") if int(s) % 5 == 0 else None)
            except MspError as exc:
                raise FpvError(f"{exc} Les fichiers sont bien copiés dans {folder}.") from exc
            out("    flash blackbox vide")
    out(f"Import terminé : {folder}")
    return folder
