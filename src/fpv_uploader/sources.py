"""Find videos and flight folders. Require explicit links for folders with several videos and logs."""
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .errors import FpvError
from .media import is_hidden, natural_key

BLACKBOX_EXTENSIONS = (".bbl", ".bfl")
BLACKBOX_NAME = "blackbox.bbl"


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


def video_extensions(cfg: Config) -> set[str]:
    return {extension.casefold() for extension in cfg.video_extensions}


def require_new(path: Path) -> None:
    # POSIX rename can replace an existing target, including a dangling symlink.
    if path.exists(follow_symlinks=False):
        raise FpvError(f"Target already exists: {path}")


def flight_files(folder: Path, extensions: set[str]) -> tuple[list[Path], list[Path], bool]:
    """List visible videos and logs in natural order, and report any subfolders."""
    try:
        children = sorted((p for p in folder.iterdir() if not is_hidden(p)), key=lambda p: natural_key(p.name))
        videos = [p for p in children if p.suffix.casefold() in extensions and p.is_file()]
        logs = [p for p in children if p.suffix.casefold() in BLACKBOX_EXTENSIONS and p.is_file()]
        return videos, logs, any(p.is_dir() for p in children)
    except OSError as exc:
        raise FpvError(f"Cannot read folder {folder}: {exc}") from exc


class _InvalidFolder(FpvError):
    """The folder was readable, but its videos and logs cannot be processed together."""


@dataclass
class ScanResult:
    sources: list[Source] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    needs_link: list[Path] = field(default_factory=list)
    errors: dict[Path, FpvError] = field(default_factory=dict)


def _link_required(folder: Path) -> str:
    return f"The blackbox logs in {folder.name} must be linked to its videos. Run fpv-uploader link {folder.name}."


def scan(cfg: Config) -> ScanResult:
    """List usable sources, linkable folders and errors independently, in natural order."""
    result = ScanResult()
    extensions = video_extensions(cfg)
    try:
        entries = sorted(cfg.videos_dir.iterdir(), key=lambda path: natural_key(path.name))
    except OSError as exc:
        result.errors[cfg.videos_dir] = FpvError(f"Cannot read videos folder {cfg.videos_dir}: {exc}")
        return result

    for entry in entries:
        if is_hidden(entry):
            continue
        try:
            if entry.is_file():
                if entry.suffix.casefold() in extensions:
                    result.sources.append(Source(entry))
                continue
            if not entry.is_dir():
                continue
            videos, logs, subfolders = flight_files(entry, extensions)
        except OSError as exc:
            result.errors[entry] = FpvError(f"Cannot read {entry}: {exc}")
            continue
        except FpvError as exc:
            result.errors[entry] = exc
            continue
        if subfolders:
            result.notes.append(f"{entry.name}: skipped subfolders")
        if logs and len(videos) == 1:
            result.sources.append(Source(videos[0], entry, logs))
        elif logs and not videos:
            result.errors[entry] = _InvalidFolder(f"{entry.name} contains blackbox logs but no video.")
        elif logs:
            if len(logs) == 1:
                result.needs_link.append(entry)
            else:
                result.errors[entry] = _InvalidFolder(_link_required(entry) + " Linking requires one complete blackbox dump.")
        elif videos:
            result.sources.extend(Source(video, entry) for video in videos)
        else:
            result.notes.append(f"{entry.name}: skipped folder with no video files")
    return result


def discover(cfg: Config) -> tuple[list[Source], list[str]]:
    """Require every source folder to be usable before the CLI starts processing."""
    result = scan(cfg)
    for error in result.errors.values():
        if not isinstance(error, _InvalidFolder):
            raise error
    errors = {**result.errors, **{folder: _link_required(folder) for folder in result.needs_link}}
    if errors:
        details = "\n".join(f"  - {errors[path]}" for path in sorted(errors, key=lambda p: natural_key(p.name)))
        raise FpvError(f"Invalid videos folder. Nothing was processed.\n{details}")
    return result.sources, result.notes
