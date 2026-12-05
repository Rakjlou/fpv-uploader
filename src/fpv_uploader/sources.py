"""Find standalone videos and flight folders (one video and its blackbox logs) in the videos directory."""
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .errors import FpvError
from .media import is_hidden, natural_key

BLACKBOX_EXTENSIONS = (".bbl", ".bfl")


@dataclass
class Source:
    video: Path
    folder: Path | None = None
    logs: list[Path] = field(default_factory=list)

    @property
    def relative(self) -> str:
        """Path stored in the state file, as either 'video' or 'folder/video'."""
        return self.video.name if self.folder is None else f"{self.folder.name}/{self.video.name}"

    @property
    def output_name(self) -> str:
        return output_name(self.relative)


def output_name(relative: str) -> str:
    """Name of the rendered video in output/, unique even if each folder contains PICT0001.AVI."""
    path = Path(relative)
    return path.stem if path.parent == Path(".") else f"{path.parent.name}_{path.stem}"


def discover(cfg: Config) -> tuple[list[Source], list[str]]:
    """List the sources to process. Raise an error before any processing if a folder is invalid."""
    extensions = {extension.casefold() for extension in cfg.video_extensions}
    try:
        entries = sorted(cfg.videos_dir.iterdir(), key=lambda path: natural_key(path.name))
    except OSError as exc:
        raise FpvError(f"Cannot read videos folder {cfg.videos_dir}: {exc}") from exc

    sources: list[Source] = []
    notes: list[str] = []
    errors: list[str] = []
    for entry in entries:
        if is_hidden(entry):
            continue
        if entry.is_file():
            if entry.suffix.casefold() in extensions:
                sources.append(Source(entry))
            continue
        if not entry.is_dir():
            continue
        try:
            children = sorted((p for p in entry.iterdir() if not is_hidden(p)),
                              key=lambda path: natural_key(path.name))
        except OSError as exc:
            raise FpvError(f"Cannot read folder {entry}: {exc}") from exc
        videos = [p for p in children if p.is_file() and p.suffix.casefold() in extensions]
        logs = [p for p in children if p.is_file() and p.suffix.casefold() in BLACKBOX_EXTENSIONS]
        if any(p.is_dir() for p in children):
            notes.append(f"{entry.name}: skipped subfolders")
        if logs and len(videos) == 1:
            sources.append(Source(videos[0], entry, logs))
        elif logs and not videos:
            errors.append(f"{entry.name} contains blackbox logs but no video.")
        elif logs:
            errors.append(
                f"{entry.name} contains {len(videos)} video(s) and blackbox logs. "
                "A flight folder must contain exactly one video."
            )
        elif videos:
            sources.extend(Source(video, entry) for video in videos)
        else:
            notes.append(f"{entry.name}: skipped folder with no video files")
    if errors:
        raise FpvError("Invalid videos folder. Nothing was processed.\n" + "\n".join(f"  - {e}" for e in errors))
    return sources, notes
