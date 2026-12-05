from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from string import Formatter
from typing import Protocol, get_type_hints

import yaml

from .errors import FpvError


class ConfigError(FpvError):
    """Erreur de configuration ou de gabarit."""


@dataclass
class Config:
    videos_dir: Path = Path("videos")
    video_extensions: list[str] = field(default_factory=lambda: [".avi"])
    tracks_dir: Path = Path("tracks")
    tracks_file: Path = Path("tracks.yaml")
    output_dir: Path = Path("output")
    done_dir: Path = Path("done")
    state_file: Path = Path("state.json")

    start_index: int = 25
    title_template: str = "Air75II - Flight #{n}"
    description_template: str = "Musique :\n{tracklist}\n"
    tracklist_line: str = "- {title} — {artist}"
    chapters_heading: str = "Chapitres :"
    chapter_intro: str = "Intro"
    chapter_template: str = "Vol {k}"

    audio_mode: str = "random"
    crossfade_seconds: float = 5
    fade_out_seconds: float = 3
    audio_bitrate: str = "192k"
    aspect: str = "4:3"

    playlist_id: str | None = None
    category_id: str = "22"
    notify_subscribers: bool = True
    made_for_kids: bool = False

    client_secret_file: Path = Path("client_secret.json")
    token_file: Path = Path("token.json")

    ffmpeg_path: Path | None = None
    ffprobe_path: Path | None = None


class _Track(Protocol):
    @property
    def title(self) -> str: ...

    @property
    def artist(self) -> str: ...


def _config_value(key: str, value: object, expected: object, directory: Path) -> object:
    if value is None and expected in (str | None, Path | None):
        return None
    if expected in (Path, Path | None):
        if isinstance(value, (str, Path)):
            try:
                return (directory / value).resolve()
            except (OSError, ValueError) as exc:
                raise ConfigError(f"Chemin invalide pour {key} : {exc}") from exc
    elif expected == list[str]:
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return value
    elif expected is float:
        if type(value) in (float, int):
            return value
    elif type(value) is expected or (expected == str | None and isinstance(value, str)):
        return value
    raise ConfigError(f"Type invalide pour {key} (attendu : {expected}).")


def _format_template(template: str, name: str, **values: str | int) -> str:
    formatter = Formatter()
    pending = [template]
    try:
        while pending:
            for _, key, format_spec, _ in formatter.parse(pending.pop()):
                if key is not None and key not in values:
                    raise ConfigError(f"Clé de gabarit inconnue {key!r} dans {name}.")
                if format_spec and "{" in format_spec:
                    pending.append(format_spec)
        return template.format(**values)
    except (ValueError, OverflowError) as exc:
        raise ConfigError(f"Gabarit invalide pour {name} : {exc}") from exc


def load_config(path: Path) -> Config:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(
            f"Configuration absente ({path}). Copiez config.example.yaml en config.yaml."
        ) from exc
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"Impossible de lire la configuration {path} : {exc}") from exc

    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"La configuration {path} doit être une table de clés et de valeurs.")

    field_types = get_type_hints(Config)
    for key in data:
        if key not in field_types:
            raise ConfigError(f"Clé de configuration inconnue : {key!r}.")

    cfg = Config()
    for key, expected in field_types.items():
        value = data.get(key, getattr(cfg, key))
        setattr(cfg, key, _config_value(key, value, expected, path.parent))

    if cfg.audio_mode not in ("random", "loop"):
        raise ConfigError("audio_mode doit valoir random ou loop.")
    if not cfg.crossfade_seconds >= 0:
        raise ConfigError("crossfade_seconds doit être supérieur ou égal à 0.")
    if not cfg.fade_out_seconds >= 0:
        raise ConfigError("fade_out_seconds doit être supérieur ou égal à 0.")
    if cfg.start_index < 1:
        raise ConfigError("start_index doit être supérieur ou égal à 1.")

    _format_template(cfg.title_template, "title_template", n=cfg.start_index)
    _format_template(cfg.description_template, "description_template", n=cfg.start_index, tracklist="", chapters="")
    _format_template(cfg.tracklist_line, "tracklist_line", title="", artist="")
    _format_template(cfg.chapter_template, "chapter_template", k=1)
    return cfg


def render_title(cfg: Config, n: int) -> str:
    title = _format_template(cfg.title_template, "title_template", n=n)
    if len(title) > 100:
        raise ConfigError("Le titre YouTube dépasse 100 caractères.")
    if "<" in title or ">" in title:
        raise ConfigError("Le titre YouTube contient un caractère interdit (< ou >).")
    return title


def render_chapter_title(cfg: Config, k: int) -> str:
    return _format_template(cfg.chapter_template, "chapter_template", k=k)


def render_description(cfg: Config, n: int, tracks: Sequence[_Track], chapters: str = "") -> str:
    """Description YouTube. Les chapitres vont à la place de {chapters}, ou à la fin si le gabarit ne l'utilise pas."""
    tracklist = "\n".join(
        _format_template(cfg.tracklist_line, "tracklist_line", title=track.title, artist=track.artist)
        for track in tracks
    )
    block = f"{cfg.chapters_heading}\n{chapters}" if chapters and cfg.chapters_heading else chapters
    description = _format_template(
        cfg.description_template, "description_template", n=n, tracklist=tracklist, chapters=block
    )
    if block and "{chapters}" not in cfg.description_template:
        description = description.rstrip("\n") + "\n\n" + block + "\n"
    try:
        size = len(description.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ConfigError("La description YouTube doit pouvoir être encodée en UTF-8.") from exc

    if size > 5000:
        raise ConfigError("La description YouTube dépasse 5000 octets UTF-8.")
    if "<" in description or ">" in description:
        raise ConfigError("La description YouTube contient un caractère interdit (< ou >).")
    return description
