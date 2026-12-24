"""The data read by the views and filled in by the station."""

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from threading import Event

from PIL.Image import Image

from ..config import validate_metadata
from ..errors import FpvError
from ..importer import Device as ImportDevice, Phase
from ..pipeline import PublishPreview
from ..render_sidecar import RenderSidecar
from ..sources import Source
from ..state import VideoRecord

PANELS = {"OSD": "osd", "Classic": "current", "Off": "off"}
VISIBILITIES = ("Public", "Unlisted", "Private")


def metadata_error(title=None, description=None):
    try:
        validate_metadata(title, description)
    except FpvError as exc:
        return str(exc)
    return ""


@dataclass
class Device:
    identity: str = ""
    detail: str = ""
    lamp: str = "absent"
    phase: Phase | None = None
    short_detail: str = ""


@dataclass
class Clip:
    path: Path
    size: int
    seconds: float | None = None
    imported: bool = False
    selected: bool = True

    @property
    def name(self):
        return self.path.name


@dataclass
class Meter:
    amount: int = 0
    total: int = 0
    rate: float = 0
    started: float | None = None

    @property
    def percent(self):
        return min(100, 100 * self.amount // self.total) if self.total else None

    def update(self, amount, total, at, started=None):
        if self.started is None:
            self.started = at if started is None else started
        self.amount, self.total = amount, total
        elapsed = at - self.started
        self.rate = amount / elapsed if elapsed > 0 else 0


@dataclass
class Lane:
    device: ImportDevice
    phase: Phase = Phase.WAITING
    meter: Meter = field(default_factory=Meter)


@dataclass(frozen=True)
class ImportPlan:
    card: Path | None
    clips: tuple[Clip, ...]
    port: str | None
    erase: bool
    erase_flash: bool


@dataclass
class ImportJob:
    plan: ImportPlan
    auto_render: bool
    lanes: dict[ImportDevice, Lane]
    cancelled: Event = field(default_factory=Event)
    done: bool = False
    error: str = ""
    folders: tuple[Path, ...] = ()

    @property
    def percent(self):
        return min((p for lane in self.lanes.values() if (p := lane.meter.percent) is not None), default=None)


@dataclass
class Step:
    name: str
    meter: Meter = field(default_factory=Meter)
    result: str = ""


@dataclass
class Job:
    steps: list[Step] = field(default_factory=list)
    cancelled: Event = field(default_factory=Event)
    done: bool = False
    error: str = ""

    @property
    def step(self):
        return self.steps[-1] if self.steps else None

    @property
    def percent(self):
        return self.step.meter.percent if self.step else None

    def begin(self, name):
        self.steps.append(Step(name))


class Status(StrEnum):
    READY = "Ready"
    QUEUED = "Queued"
    RENDERING = "Rendering"
    FAILED = "Failed"
    LINK = "Link logs"
    PROBLEM = "Problem"
    RENDERED = "Rendered"
    PUBLISHING = "Publishing"
    RESUME = "Resume"
    PUBLISHED = "Published"


@dataclass
class Recording:
    name: str
    status: Status
    clip: Clip | None = None
    source: Source | None = None
    digest: str = ""
    sidecar: RenderSidecar | None = None
    record: VideoRecord | None = None
    image: Image | None = None
    thumbnail_index: int | None = None
    problem: str = ""
    folder: Path | None = None
    selected: bool = True
    panels: str | None = None
    trim: bool | None = None
    visibility: str = "Public"
    title: str | None = None
    description: str | None = None
    preview: PublishPreview | None = None
    review_number: int | None = None
    render: Job | None = None
    publish: Job | None = None
    sync_failed: bool = False

    @property
    def display_name(self):
        if self.clip:
            return self.clip.name
        return Path(self.record.source if self.record else self.name).name

    @property
    def render_done(self):
        return self.status in (Status.RENDERED, Status.PUBLISHING, Status.RESUME, Status.PUBLISHED)

    @property
    def number(self):
        return self.record.index if self.record else (self.preview.index if self.preview else None)

    @property
    def link(self):
        return self.record.url if self.record else ""

    @property
    def pending(self):
        return (self.record.pending or "archive") if self.status == Status.RESUME else ""


@dataclass
class Log:
    number: int
    boot: int
    seconds: float
    throttle: str
    clip: str = ""


@dataclass
class Links:
    folder: Path
    clips: list[Clip]
    logs: list[Log]
    undo: list[list[str]] = field(default_factory=list)

    @property
    def mapping(self):
        return [(clip.name, [log.number for log in self.logs if log.clip == clip.name]) for clip in self.clips]

    def assign(self, key, digit):
        logs = [log for log in self.logs if key in (str(log.number), f"boot-{log.boot}")]
        if not logs:
            return
        names = ["", *(clip.name for clip in self.clips)]
        if digit is None:
            digit = (names.index(logs[0].clip) + 1) % len(names)
        if digit < len(names):
            self.undo.append([log.clip for log in self.logs])
            for log in logs:
                log.clip = names[digit]

    def undo_assignment(self):
        if self.undo:
            for log, name in zip(self.logs, self.undo.pop()):
                log.clip = name


@dataclass(frozen=True)
class Templates:
    title: str
    description: str
