"""Load and update settings, and validate the metadata used for each flight."""

import re
import textwrap
from collections.abc import Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from string import Formatter
from typing import Protocol, get_type_hints

import yaml
from yaml import tokens

from .errors import FpvError
from .osd_font import FONT
from .state import write_text_atomic

OVERLAY_STYLES = ("current", "osd", "off")
TITLE_LIMIT, DESCRIPTION_LIMIT = 100, 5000
TITLE_LINE_CHARS = 10
TITLE_MAX_LINES = 2


class ConfigError(FpvError):
    """Configuration or template error."""


@dataclass
class Config:
    videos_dir: Path = Path("videos")
    video_extensions: list[str] = field(default_factory=lambda: [".avi"])
    tracks_dir: Path = Path("tracks")
    tracks_file: Path = Path("tracks.yaml")
    output_dir: Path = Path("output")
    done_dir: Path = Path("done")
    state_file: Path = Path("state.json")

    start_index: int = 25  # First flight number when the playlist and local state have no numbered videos.
    title_template: str = "Air75II - Flight #{n}"
    thumbnail_title: str = "Tiny Whoop Sessions"
    description_template: str = "Music:\n{tracklist}\n"
    tracklist_line: str = "- {title} — {artist}"
    chapters_heading: str = "Chapters:"
    chapter_intro: str = "Intro"
    chapter_template: str = "Flight {k}"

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
    overlay_style: str = "osd"
    trim_idle: bool = True
    import_erase: bool = True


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
                raise ConfigError(f"Invalid path for {key}: {exc}") from exc
    elif expected == list[str]:
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return value
    elif expected is float:
        if type(value) in (float, int):
            return value
    elif type(value) is expected or (expected == str | None and isinstance(value, str)):
        return value
    raise ConfigError(f"Invalid type for {key} (expected {expected}).")


def _format_template(template: str, name: str, **values: str | int) -> str:
    formatter = Formatter()
    pending = [template]
    try:
        while pending:
            for _, key, format_spec, _ in formatter.parse(pending.pop()):
                if key is not None and key not in values:
                    raise ConfigError(f"Unknown template key {key!r} in {name}.")
                if format_spec and "{" in format_spec:
                    pending.append(format_spec)
        return template.format(**values)
    except (ValueError, OverflowError) as exc:
        raise ConfigError(f"Invalid template for {name}: {exc}") from exc


def title_lines(cfg: Config) -> list[str]:
    title = cfg.thumbnail_title.upper()
    for char in title:
        if char not in FONT:
            raise ConfigError(f"thumbnail_title contains a character the OSD font cannot draw: {char!r}.")
    lines = textwrap.wrap(title, width=TITLE_LINE_CHARS, break_long_words=False, break_on_hyphens=False)
    if len(lines) > TITLE_MAX_LINES or any(len(line) > TITLE_LINE_CHARS for line in lines):
        raise ConfigError(
            f"thumbnail_title must fit in {TITLE_MAX_LINES} lines of up to "
            f"{TITLE_LINE_CHARS} characters each, with whole words."
        )
    return lines


def parse_aspect(aspect: str) -> Fraction:
    try:
        if re.fullmatch(r"[0-9]+:[0-9]+", aspect):
            ratio = Fraction(aspect.replace(":", "/"))
            if ratio > 0:
                return ratio
    except (ValueError, ZeroDivisionError):
        pass
    raise ConfigError(f"aspect must be a positive W:H ratio, got {aspect!r}.")


def _load_yaml(path: Path, text: str) -> Config:
    try:
        data = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ConfigError(f"Cannot read configuration file {path}: {exc}") from exc

    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"Configuration file {path} must contain a mapping of keys to values.")

    field_types = get_type_hints(Config)
    for key in data:
        if key not in field_types:
            raise ConfigError(f"Unknown configuration key {key!r}.")

    cfg = Config()
    for key, expected in field_types.items():
        value = data.get(key, getattr(cfg, key))
        setattr(cfg, key, _config_value(key, value, expected, path.parent))

    if cfg.audio_mode not in ("random", "loop"):
        raise ConfigError("audio_mode must be random or loop.")
    if cfg.overlay_style not in OVERLAY_STYLES:
        raise ConfigError(f"overlay_style must be {' or '.join(OVERLAY_STYLES)}.")
    if not cfg.crossfade_seconds >= 0:
        raise ConfigError("crossfade_seconds must be at least 0.")
    if not cfg.fade_out_seconds >= 0:
        raise ConfigError("fade_out_seconds must be at least 0.")
    if cfg.start_index < 1:
        raise ConfigError("start_index must be at least 1.")
    parse_aspect(cfg.aspect)

    _format_template(cfg.title_template, "title_template", n=cfg.start_index)
    title_lines(cfg)
    _format_template(cfg.description_template, "description_template", n=cfg.start_index, tracklist="", chapters="")
    _format_template(cfg.tracklist_line, "tracklist_line", title="", artist="")
    _format_template(cfg.chapter_template, "chapter_template", k=1)
    return cfg


def _read_config(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(
            f"Configuration file missing ({path}). Copy config.example.yaml to config.yaml."
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"Cannot read configuration file {path}: {exc}") from exc


def load_config(path: Path) -> Config:
    return _load_yaml(path, _read_config(path))


_LINE_BREAK = r"\r\n|[\r\n\x85\u2028\u2029]"


def _block_scalar_suffix(text: str) -> str:
    # PyYAML includes the header comment and trailing blank lines in the scalar's marks.
    header = re.split(_LINE_BREAK, text, maxsplit=1)[0]
    comment = re.sub(r"^[|>][1-9+-]*", "", header)
    trailing = re.search(rf"(?:(?:{_LINE_BREAK})[ \t]*)+\Z", text)
    return comment + (trailing[0] if trailing else "")


def _scalar_edit(text, key, node, syntax, value):
    if not isinstance(node, yaml.ScalarNode):
        raise ConfigError(f"Only scalar values can be edited ({key.value}).")
    end = key.end_mark.index
    position = next(i for i, token in enumerate(syntax) if token.end_mark.index > end)
    separator = syntax[position]
    if not isinstance(separator, tokens.ValueToken):
        return end, end, ": " + value
    token = syntax[position + 1]
    if isinstance(token, (tokens.AnchorToken, tokens.AliasToken, tokens.TagToken)):
        raise ConfigError(f"Cannot edit a YAML anchor, alias or tag ({key.value}).")
    if token.start_mark.index >= node.end_mark.index:
        end = separator.end_mark.index
        return end, end, " " + value
    start, end = token.start_mark.index, node.end_mark.index
    suffix = _block_scalar_suffix(text[start:end]) if node.style in ("|", ">") else ""
    return start, end, value + suffix


def _edit_yaml(text: str, changes: dict) -> str:
    root = yaml.compose(text)
    syntax = list(yaml.scan(text))
    mapping = root if isinstance(root, yaml.MappingNode) else None
    if mapping is None and root is not None and root.tag != "tag:yaml.org,2002:null":
        raise ConfigError("The configuration must contain a mapping of keys to values.")
    existing = {key.value: (key, node) for key, node in mapping.value
                if isinstance(key, yaml.ScalarNode)} if mapping is not None else {}
    edits = []
    missing = []
    field_types = get_type_hints(Config)
    for key, value in changes.items():
        if key not in field_types:
            raise ConfigError(f"Unknown configuration key {key!r}.")
        if isinstance(value, Path):
            value = str(value)
        if field_types[key] == list[str] or type(value) not in (str, bool, int, float, type(None)):
            raise ConfigError(f"Only scalar values can be edited ({key}).")
        # Keep new values on one line. Quoting also keeps YAML keywords in strings literal.
        encoded = yaml.safe_dump(
            value, default_flow_style=True, default_style='"' if isinstance(value, str) else None,
            allow_unicode=True, width=float("inf"),
        ).removesuffix("\n...\n").removesuffix("\n")
        if key in existing:
            edits.append(_scalar_edit(text, *existing[key], syntax, encoded))
        else:
            missing.append(f"{key}: {encoded}")
    if missing:
        if mapping is not None and mapping.flow_style:
            before_end = next(i for i, token in enumerate(syntax) if token.end_mark.index == mapping.end_mark.index
                              and isinstance(token, tokens.FlowMappingEndToken))
            at = syntax[before_end].start_mark.index
            comma = ", " if existing and not isinstance(syntax[before_end - 1], tokens.FlowEntryToken) else ""
            edits.append((at, at, comma + ", ".join(missing)))
        elif root is not None and mapping is None and root.start_mark.index != root.end_mark.index:
            edits.append((root.start_mark.index, root.end_mark.index, "{" + ", ".join(missing) + "}"))
        else:
            newline = re.search(_LINE_BREAK, text)
            ending = newline[0] if newline else "\n"
            at = next((token.start_mark.index for token in syntax if isinstance(token, tokens.DocumentEndToken)),
                      len(text))
            indent = " " * next(iter(existing.values()))[0].start_mark.column if existing else ""
            prefix = "" if not text[:at].lstrip("\ufeff") or re.search(rf"(?:{_LINE_BREAK})\Z", text[:at]) else ending
            edits.append((at, at, prefix + "".join(f"{indent}{line}{ending}" for line in missing)))
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def update_config(path: Path, changes: dict) -> None:
    """Replace top-level YAML values in place and validate the edit before installing it."""
    original = _read_config(path)
    try:
        edited = _edit_yaml(original, changes)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ConfigError(f"Cannot edit configuration file {path}: {exc}") from exc
    _load_yaml(path, edited)
    if edited == original:
        return

    try:
        write_text_atomic(path, edited, preserve_mode=True)
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"Cannot write configuration file {path}: {exc}") from exc


def validate_metadata(title: str | None = None, description: str | None = None) -> None:
    """Validate either or both YouTube fields, whether generated or edited."""
    if title is not None:
        if not title.strip():
            raise ConfigError("The YouTube title must not be empty.")
        if len(title) > TITLE_LIMIT:
            raise ConfigError(f"The YouTube title exceeds {TITLE_LIMIT} characters.")
        if "<" in title or ">" in title:
            raise ConfigError("The YouTube title contains a disallowed character (< or >).")
    if description is not None:
        try:
            size = len(description.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ConfigError("The YouTube description must be encodable as UTF-8.") from exc
        if size > DESCRIPTION_LIMIT:
            raise ConfigError(f"The YouTube description exceeds {DESCRIPTION_LIMIT} UTF-8 bytes.")
        if "<" in description or ">" in description:
            raise ConfigError("The YouTube description contains a disallowed character (< or >).")


def render_title(cfg: Config, n: int) -> str:
    title = _format_template(cfg.title_template, "title_template", n=n)
    validate_metadata(title=title)
    return title


def parse_title_number(cfg: Config, title: str) -> int | None:
    pattern = "".join(
        re.escape(literal) + (r"(\d+)" if field_name == "n" else "")
        for literal, field_name, _, _ in Formatter().parse(cfg.title_template)
    )
    # Titles get edited by hand on YouTube, and missing one could reuse its flight number.
    match = re.match(pattern, title, re.IGNORECASE)
    return int(match[1]) if match and match.groups() else None


def render_chapter_title(cfg: Config, k: int) -> str:
    return _format_template(cfg.chapter_template, "chapter_template", k=k)


def render_description(cfg: Config, n: int, tracks: Sequence[_Track], chapters: str = "") -> str:
    """Build a YouTube description. Replace {chapters} with the chapters or append them if the placeholder is absent."""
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
    validate_metadata(description=description)
    return description
