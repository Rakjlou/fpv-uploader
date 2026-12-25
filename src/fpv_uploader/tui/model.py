"""The data read by the views and filled in by the station."""

import re
from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from threading import Event

import numpy as np
from PIL.Image import Image

from ..config import validate_metadata
from ..errors import FpvError
from ..importer import Device as ImportDevice, Phase
from ..pipeline import PublishPreview
from ..render_sidecar import RenderSidecar
from ..sources import Source
from ..state import VideoRecord
from ..sync_trace import FlowSample

PANELS = {"OSD": "osd", "Classic": "current", "Off": "off"}
VISIBILITIES = ("Public", "Unlisted", "Private")
SYNC_STAGES = ("OPTICAL FLOW", "SYNC LOCK")
KEPT_PICTURES = 60  # flow samples that keep their frame once optical flow is over
ALL_CLIPS = -1      # assignment of a log to every clip


def metadata_error(title=None, description=None):
    try:
        validate_metadata(title, description)
    except FpvError as exc:
        return str(exc)
    return ""


@lru_cache(maxsize=4096)  # the views ask for the names of the whole library on every tick
def flight_label(source):
    path = Path(source)
    folder = path.parent.name or path.name
    match = re.fullmatch(r"flight_(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})(\d{2})(?:_(\d+))?", folder)
    if not match:
        return str(path)
    date, hour, minute, second, part = match.groups()
    return f"{date[2:]} {hour}:{minute}:{second}" + (f"·{part}" if part else "")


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
class SyncTrace:
    """The sync_trace items of one render, in memory only."""

    samples: list = field(default_factory=list)  # flow samples, for their pictures
    later: list = field(default_factory=list)    # (arrival time, item) of the scenes after optical flow
    times: np.ndarray = field(default_factory=lambda: np.empty(0))       # motion of all flow samples
    rates: np.ndarray = field(default_factory=lambda: np.empty((3, 0)))

    def __bool__(self):
        return bool(self.samples or self.later)

    def add(self, item, now):
        if isinstance(item, FlowSample):
            self.samples.append(item)
            self.times = np.concatenate((self.times, item.times))
            self.rates = np.concatenate((self.rates, item.rates), axis=1)
            return
        if not self.later:
            self.thin()
        self.later.append((now, item))  # the arrival time paces the replay

    def thin(self):
        """Keep evenly spaced pictures. The motion of the others stays in `times` and `rates`."""
        if len(self.samples) > KEPT_PICTURES:
            kept = np.linspace(0, len(self.samples) - 1, KEPT_PICTURES).round().astype(int)
            self.samples = [self.samples[i] for i in kept]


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
    render_frame: object | None = None
    sync_failed: bool = False
    trace: SyncTrace = field(default_factory=SyncTrace)  # of the last render

    @property
    def display_name(self):
        return flight_label(self.record.source if self.record else self.name)

    def drop_preview(self):
        """Discard the preview, but remember the flight number that edited text was written for."""
        if self.preview and self.review_number is None and (self.title is not None or self.description is not None):
            self.review_number = self.preview.index
        self.preview = None

    @property
    def sync_running(self):
        return bool(self.status == Status.RENDERING and self.render.step
                    and self.render.step.name in SYNC_STAGES)

    @property
    def sync_error(self):
        return self.render.error if self.status == Status.FAILED and self.sync_failed and self.render else ""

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
    clips: set[str] = field(default_factory=set)  # empty while unassigned


@dataclass
class Links:
    folder: Path
    clips: list[Clip]
    logs: list[Log]
    undo: list[list[set[str]]] = field(default_factory=list)

    @property
    def mapping(self):
        return [(clip.name, [log.number for log in self.logs if clip.name in log.clips]) for clip in self.clips]

    def assign(self, key, digit):
        """Assign a log or boot: a clip number, 0 for none, ALL_CLIPS, or None for the next of these."""
        logs = [log for log in self.logs if key in (str(log.number), f"boot-{log.boot}")]
        if not logs:
            return
        every = {clip.name for clip in self.clips}
        choices = [set(), *({clip.name} for clip in self.clips)]
        if every not in choices:
            choices.append(every)
        if digit is None:
            chosen = choices[(choices.index(logs[0].clips) + 1) % len(choices)]
        elif digit == ALL_CLIPS:
            chosen = every
        elif digit <= len(self.clips):
            chosen = choices[digit]
        else:
            return
        self.undo.append([log.clips for log in self.logs])
        for log in logs:
            log.clips = set(chosen)

    def undo_assignment(self):
        if self.undo:
            for log, clips in zip(self.logs, self.undo.pop()):
                log.clips = clips


@dataclass(frozen=True)
class Templates:
    title: str
    description: str
