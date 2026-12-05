"""Inventaire du dossier des vidéos : vidéos seules, ou dossiers de vol (une vidéo et ses journaux blackbox)."""
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .errors import FpvError
from .media import natural_key

BLACKBOX_EXTENSIONS = (".bbl", ".bfl")


@dataclass
class Source:
    video: Path
    folder: Path | None = None
    logs: list[Path] = field(default_factory=list)

    @property
    def relative(self) -> str:
        """Chemin enregistré dans l'état : « vidéo » ou « dossier/vidéo »."""
        return self.video.name if self.folder is None else f"{self.folder.name}/{self.video.name}"

    @property
    def output_name(self) -> str:
        return output_name(self.relative)


def output_name(relative: str) -> str:
    """Nom du montage dans output/, unique même si chaque dossier contient un PICT0001.AVI."""
    path = Path(relative)
    return path.stem if path.parent == Path(".") else f"{path.parent.name}_{path.stem}"


def discover(cfg: Config) -> tuple[list[Source], list[str]]:
    """Liste les sources à traiter. Lève une erreur, avant tout traitement, si un dossier est incohérent."""
    extensions = {extension.casefold() for extension in cfg.video_extensions}
    try:
        entries = sorted(cfg.videos_dir.iterdir(), key=lambda path: natural_key(path.name))
    except OSError as exc:
        raise FpvError(f"Impossible de lire le dossier des vidéos {cfg.videos_dir} : {exc}") from exc

    sources: list[Source] = []
    notes: list[str] = []
    errors: list[str] = []
    for entry in entries:
        if entry.is_file():
            if entry.suffix.casefold() in extensions:
                sources.append(Source(entry))
            continue
        if not entry.is_dir():
            continue
        try:
            children = sorted(entry.iterdir(), key=lambda path: natural_key(path.name))
        except OSError as exc:
            raise FpvError(f"Impossible de lire le dossier {entry} : {exc}") from exc
        videos = [p for p in children if p.is_file() and p.suffix.casefold() in extensions]
        logs = [p for p in children if p.is_file() and p.suffix.casefold() in BLACKBOX_EXTENSIONS]
        if any(p.is_dir() for p in children):
            notes.append(f"{entry.name} : sous-dossiers ignorés")
        if logs and len(videos) == 1:
            sources.append(Source(videos[0], entry, logs))
        elif logs and not videos:
            errors.append(f"{entry.name} contient des journaux blackbox mais aucune vidéo.")
        elif logs:
            errors.append(
                f"{entry.name} contient {len(videos)} vidéos et des journaux blackbox : "
                "un dossier de vol ne doit contenir qu'une seule vidéo."
            )
        elif videos:
            sources.extend(Source(video, entry) for video in videos)
        else:
            notes.append(f"{entry.name} : aucun fichier vidéo, dossier ignoré")
    if errors:
        raise FpvError("Dossier des vidéos invalide, rien n'a été traité :\n" + "\n".join(f"  - {e}" for e in errors))
    return sources, notes
