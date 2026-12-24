"""Station data shared by the simulator and views, without terminal or I/O dependencies."""

from dataclasses import dataclass, field
from pathlib import Path
from string import Formatter

from fpv_uploader.console import format_clock as duration

TRACE_PATH = Path(__file__).with_name("sync_trace.npz")
SYNC_SCENE_SECONDS = (6, 2.4, 3.8, 2.8)
TITLE_LIMIT, DESCRIPTION_LIMIT = 100, 5000


def metadata_error(title: str | None, description: str) -> str:
    if ((title is not None and (not title.strip() or len(title) > TITLE_LIMIT))
            or len(description.encode()) > DESCRIPTION_LIMIT):
        return (f"Preview needs a title within {TITLE_LIMIT} characters and a description "
                f"within {DESCRIPTION_LIMIT} bytes.")
    if title is not None and ("<" in title or ">" in title):
        return "The YouTube title contains a disallowed character (< or >)."
    if "<" in description or ">" in description:
        return "The YouTube description contains a disallowed character (< or >)."
    return ""


@dataclass
class Device:
    name: str
    identity: str = ""
    detail: str = ""
    lamp: str = "absent"


@dataclass
class Clip:
    name: str
    seconds: float
    mb: int
    imported: bool = False
    selected: bool = True
    disk: bool = False

    def toggle(self):
        self.selected = not self.selected


@dataclass
class Log:
    number: int
    boot: int
    seconds: int
    throttle: str
    clip: str = ""


@dataclass
class Lane:
    name: str
    total: float
    rate: float
    amount: float = 0
    phase: str = ""
    hold: float = 0
    verified: bool = False
    failed: bool = False
    elapsed: float = 0

    @property
    def percent(self):
        return min(100, int(100 * self.amount / self.total))


@dataclass
class Import:
    clips: list[Clip]
    logs: list[Log]
    lanes: list[Lane]
    erase: bool
    auto_render: bool
    done: bool = False

    @property
    def failed(self):
        return any(lane.failed for lane in self.lanes)


@dataclass
class Step:
    name: str
    seconds: float
    result: str


@dataclass
class Job:
    steps: list[Step]
    index: int = 0
    elapsed: float = 0
    error: str = ""
    simulated: str = ""

    @property
    def step(self):
        return self.steps[self.index] if self.index < len(self.steps) else None

    @property
    def percent(self):
        total = sum(step.seconds for step in self.steps)
        spent = sum(step.seconds for step in self.steps[:self.index]) + self.elapsed
        return min(100, int(100 * spent / total))


@dataclass
class Recording:
    clip: Clip
    logs: list[Log] = field(default_factory=list)
    status: str = "Ready"
    selected: bool = True
    panels: str = "OSD"
    trim: bool = True
    tracks: tuple[str, ...] = ()
    idle: list[tuple[int, int]] = field(default_factory=list)
    chapter_starts: list[tuple[int, int]] = field(default_factory=list)  # source and trimmed seconds
    number: int = 0
    title: str | None = None
    description: str | None = None
    visibility: str = "Public"
    playlist: str = "FPV flights"
    render: Job | None = None
    publish: Job | None = None
    payload: tuple[str, str] | None = None
    link: str = ""
    chapters: str = ""

    @property
    def name(self):
        return self.clip.name

    @property
    def telemetry(self):
        return self.panels != "Off" and bool(self.logs)

    @property
    def render_done(self):
        return self.status in ("Rendered", "Publishing", "Published")


@dataclass
class Templates:
    title: str
    description: str

    def fill(self, title: bool, **values):
        template = self.title if title else self.description
        for _, name, spec, conversion in Formatter().parse(template):
            if name is not None and (name not in values or spec or conversion):
                raise ValueError(f"Invalid placeholder {{{name}}}")
        return template.format_map(values)
