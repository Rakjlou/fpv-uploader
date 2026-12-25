"""Present the station as three stages and keep job state out of the views."""

from asyncio import Lock, to_thread
from functools import partial
from inspect import isawaitable
from itertools import groupby, islice
from pathlib import Path
from time import monotonic

from rich.text import Text
from textual import events, on
from textual.app import App
from textual.binding import Binding
from textual.command import DiscoveryHit, Hit, Provider
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.compose import compose
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import Button, DataTable, Footer, Input, RichLog, Select, Static, TextArea

from ..config import DESCRIPTION_LIMIT, TITLE_LIMIT
from ..console import format_clock
from ..errors import FpvError
from ..importer import Device as ImportDevice, Phase
from .icons import CARD, DRONE, sprite
from .model import ALL_CLIPS, PANELS, VISIBILITIES, Status, Templates, metadata_error
from .scope import SyncReplay, SyncScope, playback
from .preview import RenderPreview
from .station import EVENT_LIMIT, Station
from .widgets import (AMBER, CLIP_COLORS, GREEN, MUTED, OSD_WHITE, RED, SURFACE,
                      Checkbox, Readout, Rows, Thumbnail, checked, gauge, timeline)

STAGES = ("Import", "Render", "Publish")
DEVICE_NAMES = {ImportDevice.CARD: "SD CARD", ImportDevice.DRONE: "DRONE"}
PHASE_NAMES = {
    Phase.WAITING: "Waiting",
    Phase.COPYING: "Copy",
    Phase.VERIFYING: "Verify",
    Phase.VERIFIED: "Verified",
    Phase.ERASING: "Erase",
    Phase.SAFE: "Safe to unplug",
    Phase.EJECT_REQUIRED: "Eject in the operating system",
}
DRONE_PHASE_NAMES = {Phase.COPYING: "Download", Phase.VERIFYING: "Decode check"}
PHASE_COLORS = {Phase.ERASING: RED, Phase.VERIFIED: GREEN, Phase.SAFE: GREEN}
FIELDS = (Input, TextArea)
GO_GUARD_SECONDS = .6


def line(text="", id=None, classes=None):
    return Static(text, id=id, classes=classes, markup=False)


def select(id, choices, value):
    options = choices if isinstance(choices, dict) else {name: name for name in choices}
    return Select([(label, key) for key, label in options.items()], value=value, allow_blank=False,
                  type_to_search=False, id=id, compact=True)


def button(text, id, **kwargs):
    return Button(text, id=id, flat=True, compact=True, **kwargs)


def secondary(text, id):
    return button(text, id, classes="secondary")


def watch_buttons(record):
    return [button("v  Watch sync", "watch-sync")] if record.trace else []


def split(left, right, id=None):
    return Horizontal(Vertical(*left, classes="left"), Vertical(*right, classes="right"),
                      id=id, classes="split")


def phase_name(device, phase):
    return DRONE_PHASE_NAMES.get(phase, PHASE_NAMES[phase]) if device == ImportDevice.DRONE else PHASE_NAMES[phase]


def import_caption(station, plan):
    retrying = station.retrying_import
    if station.config_error:
        return "CHECK CONFIGURATION"
    if not plan.card:
        return "INSERT THE DVR CARD"
    if not station.card_loaded:
        return "CHECKING CARD CLIPS"
    if not plan.clips:
        return "NO CLIPS LEFT TO RETRY" if retrying else "SELECT CARD CLIPS"
    verb = "RETRY" if retrying else "IMPORT"
    count = len(plan.clips)
    data = "+ BLACKBOX" if plan.port else "WITHOUT BLACKBOX"
    if not plan.erase:
        result = "KEEP ORIGINALS"
    else:
        flash = " + FLASH" if plan.erase_flash else " · KEEP FLASH" if plan.port else ""
        result = "ERASE COPIED CLIPS" + flash
    return f"{verb} {count} {'CLIP' if count == 1 else 'CLIPS'} {data}\n{result}"


class Confirm(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "dismiss(False)", show=False)]

    def __init__(self, title, copy, accept="Close", cancel=True):
        super().__init__()
        self.heading, self.copy, self.accept, self.cancel = title, copy, accept, cancel

    def compose(self):
        with Vertical(id="confirm-dialog" if self.cancel else "help-dialog"):
            yield line(self.heading, classes="section")
            yield VerticalScroll(line(self.copy), id="confirm-copy", classes="gap")
            with Horizontal(classes="dialog-buttons"):
                if self.cancel:
                    yield secondary("Cancel", "cancel")
                yield button(self.accept, "confirm")

    def on_mount(self):
        self.query_one("#cancel" if self.cancel else "#confirm").focus()

    def on_button_pressed(self, event):
        self.dismiss(event.button.id == "confirm")


class TemplateDialog(ModalScreen[Templates | None]):
    BINDINGS = [Binding("escape", "leave", priority=True, show=False)]

    def __init__(self, station, recording):
        super().__init__()
        self.station, self.recording = station, recording
        self.target = "template-title"

    def compose(self):
        templates = self.station.templates
        with Vertical(id="templates-dialog"):
            yield split([
                line("TITLE TEMPLATE", classes="section"),
                Input(templates.title, id="template-title", compact=True),
            ], [line("DESCRIPTION TEMPLATE", classes="section"),
                TextArea(templates.description, id="template-description", compact=True)])
            yield line(f"PREVIEW · {self.recording.name}", classes="section gap")
            yield VerticalScroll(line(id="template-preview"), id="template-sample")
            with Horizontal(classes="chips"):
                for name in ("n", "tracklist", "chapters"):
                    yield secondary("{" + name + "}", "chip-" + name)
            yield line(id="template-error")
            with Horizontal(classes="dialog-buttons"):
                yield secondary("Cancel", "cancel")
                yield button("Save templates", "save")

    def on_mount(self):
        self.refresh_preview()

    def on_descendant_focus(self, event: events.DescendantFocus):
        if isinstance(event.widget, FIELDS):
            self.target = event.widget.id

    @on(Input.Changed)
    @on(TextArea.Changed)
    def refresh_preview(self):
        self.draft = Templates(self.query_one(Input).value, self.query_one(TextArea).text)
        try:
            title, description = (self.station.text(self.recording, field, self.draft)
                                  for field in (True, False))
            self.query_one("#template-preview", Static).update(f"{title}\n\n{description}")
            error = metadata_error(title, description)
        except FpvError as exc:
            error = str(exc)
        self.query_one("#template-error", Static).update(Text(error, RED))
        self.query_one("#save", Button).disabled = bool(error)

    def action_leave(self):
        if isinstance(self.focused, FIELDS):
            self.query_one("#cancel").focus()
        else:
            self.dismiss(None)

    def on_button_pressed(self, event):
        name = event.button.id
        if name.startswith("chip-"):
            target = self.query_one(f"#{self.target}")
            value = "{" + name[5:] + "}"
            if isinstance(target, Input):
                target.insert_text_at_cursor(value)
            else:
                target.insert(value, target.cursor_location)
            target.focus()
        else:
            self.dismiss(self.draft if name == "save" else None)


def duration(seconds):
    return "—" if seconds is None else format_clock(round(seconds))


def transfer(meter):
    if not meter.rate:
        return ""
    rate = meter.rate
    speed = f"{rate / 1000:.0f} KB/s" if rate < 1e6 else f"{rate / 1e6:.1f} MB/s"
    if meter.amount >= meter.total:
        return f"  AVG {speed}"
    return f"  {speed}  ETA {duration((meter.total - meter.amount) / rate)}"


class StationCommands(Provider):
    def commands(self):
        for index, name in enumerate(STAGES, 1):
            yield f"Go to {name.title()}", partial(self.app.show_stage, index)
            yield f"{name.title()} · GO", partial(self.app.stage_go, index)
        for label, action in self.app.context_actions().values():
            yield label, partial(self.app.action_context, action)

    async def discover(self):
        for label, callback in self.commands():
            yield DiscoveryHit(label, callback)

    async def search(self, query):
        matcher = self.matcher(query)
        for label, callback in self.commands():
            if score := matcher.match(label):
                yield Hit(score, matcher.highlight(label), callback)


class FpvUploaderApp(App[None]):
    TITLE = "FPV ground station"
    CSS_PATH = "app.tcss"
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-wide")]
    COMMANDS = {StationCommands}
    BINDINGS = [
        *(Binding(str(i), f"stage({i})", show=False) for i in range(10)),
        Binding("g", "go", "GO"),
        Binding("a", "auto", show=False),
        Binding("l", "log", "Log"),
        Binding("question_mark", "help", "Help", key_display="?"),
        Binding("ctrl+q,ctrl+c", "quit", "Quit", priority=True),
        Binding("escape", "leave", show=False, priority=True),
        *(Binding(key, f"context('{action}')", label) for key, label, action in (
            ("space", "Toggle", "toggle"), ("ctrl+a", "All", "all"), ("k", "Link logs", "link"),
            ("r", "Render again", "reroll"), ("x", "Unassign", "unassign"), ("u", "Undo", "undo"),
            ("b", "All clips", "every"),
            ("o", "Open", "open"), ("t", "Templates", "templates"), ("v", "Watch sync", "watch"),
        )),
    ]

    def __init__(self, config_path: Path, *, station: Station | None = None):
        super().__init__()
        self.config_path = config_path
        self.station = station if station is not None else Station(config_path)
        self.register_theme(Theme("osd", AMBER, warning=AMBER, error=RED, success=GREEN,
                                  accent=AMBER, foreground=OSD_WHITE, background="#121315",
                                  surface=SURFACE, panel="#24272B", variables={"text-muted": MUTED}))
        self.theme = "osd"
        self.log_open = False
        self.draw_lock = Lock()
        self.painted = {}
        self.log_count = 0
        self.stage, self.linking = 1, False
        self.saving_links = False
        self.render_focus = self.publish_focus = ""
        self.follow_import = False
        self.follow_auto = False
        self.import_action = None
        self.handoff = None
        self.go_guard = 0.0
        self.body_key = None

    def compose(self):
        with Horizontal(id="stages"):
            for i, name in enumerate(STAGES, 1):
                yield button(name, f"stage-{i}")
            yield line(id="devices")
            yield button("A AUTO OFF", "auto", tooltip="Verify, erase clips + flash, render and publish publicly")
        yield VerticalScroll(id="view")
        yield Horizontal(button("g  Import", "go"), id="actions")
        yield line(id="event-last")
        yield RichLog(id="event-log", max_lines=EVENT_LIMIT, min_width=1, wrap=True, auto_scroll=False)
        yield Footer(compact=True)

    async def on_mount(self):
        self.query_one("#event-log").display = False
        self.station.start()
        self.station.tick()
        await self.redraw()
        self.set_interval(.08, self.tick)

    async def on_unmount(self):
        await to_thread(self.station.close)

    async def tick(self):
        if not self.is_running:
            return
        s = self.station
        s.tick(allow_flow=not isinstance(self.screen, ModalScreen))
        if s.stopping and s.settled:
            self.exit()
            return
        if isinstance(self.screen, ModalScreen):
            return
        if self.saving_links and "link" not in s.working:
            self.saving_links = False
            if s.links is None:
                self.linking = False
                self.render_focus = ""
        job = s.import_job
        if s.auto_job:
            self.follow_auto = True
            self.stage = 1 if not s.auto_job.done else 3 if s.batch else 2
        elif self.follow_auto:
            self.follow_auto = False
            if s.auto:
                self.stage = 1
        if s.batch:
            self.publish_focus = s.batch[0].name  # if the batch stops here, the user must see why
        if self.follow_import and job and job.error:
            self.leave_flow()
        if self.follow_import and job and job.folders and self.stage in (1, 2):
            target = next((r for r in s.recordings if r.folder in job.folders and s.can_link(r)), None)
            if self.stage == 1 and target:
                self.stage, self.linking, self.render_focus = 2, True, target.name
                self.go_guard = monotonic() + GO_GUARD_SECONDS
                s.inspect_links(target)
            elif job.auto_render and not self.linking:
                if record := s.imported_record(job, Status.RENDERING, Status.QUEUED, Status.FAILED):
                    self.stage, self.render_focus = 2, record.name
                    if record.status == Status.FAILED:
                        self.leave_flow()
                elif record := s.imported_record(job, Status.RENDERED):
                    self.open_publish(record)
        if self.handoff:
            record = s.get(self.handoff)
            if record is None or record.status == Status.FAILED:
                self.handoff = None
            elif record.status == Status.RENDERED and not any(
                    r.status in (Status.RENDERING, Status.QUEUED) for r in self.render_queue):
                self.open_publish(record)
        if self.stage == 3 and not s.batch:
            s.prepare_publish(self.publish_record)
        await self.redraw()

    def open_publish(self, record):
        self.stage, self.publish_focus, self.linking = 3, record.name, False
        self.go_guard = monotonic() + GO_GUARD_SECONDS
        self.leave_flow()

    def leave_flow(self):
        self.handoff, self.follow_import = None, False

    def on_descendant_focus(self, event: events.DescendantFocus):
        if isinstance(event.widget, FIELDS) or isinstance(event.widget.parent, Select):
            self.leave_flow()

    @property
    def render_queue(self):
        return [r for r in self.station.recordings if not r.render_done]

    @property
    def render_record(self):
        queue = self.render_queue
        return (self.station.active(Status.RENDERING)
                or next((r for r in queue if r.name == self.render_focus), queue[0] if queue else None))

    @property
    def render_target(self):
        return next((r for r in self.publish_records if r.status in (Status.RENDERED, Status.RESUME)), None)

    @property
    def publish_records(self):
        return [r for r in self.station.recordings if r.status in (Status.RENDERED, Status.PUBLISHING, Status.RESUME)]

    @property
    def publish_record(self):
        if self.station.batch:
            return self.station.batch[0]
        records = self.publish_records
        return next((r for r in records if r.name == self.publish_focus), records[0] if records else None)

    def show_preview(self, record):
        if not record or record.render_frame is None:
            return False
        scenes = record.trace.later
        return not scenes or playback(scenes, self.station.clock()) == (len(scenes) - 1, 1.0)

    def layout_key(self):
        s = self.station
        if self.stage == 1:
            j = s.import_job
            if j:
                return (1, id(j), j.done)
            return (1, tuple((c.path, c.imported) for c in s.clips), s.drone.lamp, s.flash,
                    s.drone.detail, s.card.detail, s.card_loaded, s.erase, s.config_error, s.auto, bool(s.cfg),
                    "card" in s.working, "probe" in s.working)
        if self.stage == 2:
            if self.linking:
                return (2, "link", id(s.links), s.link_error, "link" in s.working)
            r = self.render_record
            return (2, tuple((record.name, record.status) for record in self.render_queue), r.name if r else None,
                    bool(r and r.source and r.source.logs), r.sync_failed if r else False,
                    bool(r and r.trace), self.show_preview(r), s.cfg and (s.cfg.overlay_style, s.cfg.trim_idle))
        r = self.publish_record
        return (3, tuple((record.name, record.status) for record in self.publish_records),
                r.name if r else None, id(r.preview) if r else None, id(r.image) if r else None,
                s.authorized, s.playlist_label, s.youtube.detail, r.pending if r else None,
                bool(r and r.trace), tuple(s.playlists.items()), bool(s.batch), id(s.last_upload), bool(s.cfg))

    def set_text(self, id, value, *, layout=False):
        before = self.painted.get(id)
        if before != value:
            layout = layout or before is None or str(before).count("\n") != str(value).count("\n")
            self.painted[id] = value
            self.query_one("#" + id, Static).update(value, layout=layout)

    async def redraw(self):
        # The timer and an input handler can both try to mount a view.
        async with self.draw_lock:
            if not self.is_running or isinstance(self.screen, ModalScreen):
                return
            await self.draw()

    async def draw(self):
        s = self.station
        key = self.layout_key()
        if key != self.body_key:
            self.body_key = key
            view = self.query_one("#view")
            self.screen.set_class(self.stage == 1 and not s.import_job, "importing-idle")
            old = self.query_one_optional(Rows)
            old_row = old.cursor_row if old else 0
            old_id = old.id if old else None
            await view.remove_children()
            if not self.is_running:
                return
            await view.mount_all(compose(view, self.build_view()))
            if not self.is_running or isinstance(self.screen, ModalScreen):
                return
            if key != self.layout_key():
                self.body_key = None
                return
            view.scroll_home(animate=False)
            table = self.query_one_optional(Rows)
            focus = table if table and table.row_count else self.query_one("#go")
            if table and table.row_count:
                names = [name for name, _ in table.cells]
                if table.id in ("recordings", "publish-list"):
                    record = self.render_record if table.id == "recordings" else self.publish_record
                    if record and record.name in names:
                        table.move_cursor(row=names.index(record.name), scroll=False)
                elif table.id == old_id:
                    table.move_cursor(row=min(old_row, table.row_count - 1), scroll=False)
            focus.focus(scroll_visible=False)
            self.painted.clear()
            self.refresh_bindings()
        self.paint_header()
        caption, action = self.go_state()
        self.import_action = action if self.stage == 1 else None
        go = self.query_one("#go", Button)
        if go.label.plain != f"g  {caption}":
            go.label = f"g  {caption}"
        go.disabled = action is None or s.stopping
        message = s.flow_error or s.events[-1]
        if s.auto and not s.auto_job:
            message = f"Auto · verified erase → sync → render → PUBLIC / {s.playlist_label}"
        elif self.stage == 1 and not s.import_job and message == "Watching USB and card reader.":
            message = "Auto · 1 clip + blackbox → verified erase → render → PUBLIC"
        self.set_text("event-last", message)
        if self.log_open and self.log_count != s.event_count:
            self.paint_events()
        self.paint_view()

    def device_lamp(self, name, device):
        s = self.station
        if device is s.drone:
            working = "probe" in s.working or bool(s.drone.short_detail)
            online = bool(s.port)
        elif device is s.card:
            working = "card" in s.working
            online = bool(s.card_root)
        else:
            working = bool(s.working.keys() & {"account", "publish", "preview"})
            online = s.authorized
        if working or device.lamp == "busy" or device.phase == Phase.EJECT_REQUIRED:
            symbol, color = "◆", AMBER
        elif online and device.lamp in ("ready", "safe"):
            symbol, color = "●", GREEN
        else:
            symbol, color = "○", MUTED
        return Text(f"{symbol} {name}", f"bold {color}")

    def paint_header(self):
        s = self.station
        lamps = (self.device_lamp("Drone", s.drone), self.device_lamp("SD", s.card),
                 self.device_lamp("YT" if self.size.width < 100 else "YouTube", s.youtube))
        self.set_text("devices", Text("   ").join(lamps))
        auto = self.query_one("#auto", Button)
        label = "A AUTO ON" if s.auto else "A AUTO OFF"
        if auto.label.plain != label:
            auto.label = label
        auto.set_class(s.auto, "on")
        auto.disabled = not self.can_toggle_auto()
        counts = (len(s.plan.clips) if not s.import_job else 0, len(self.render_queue), len(self.publish_records))
        for index, (name, count) in enumerate(zip(STAGES, counts), 1):
            tab = self.query_one(f"#stage-{index}", Button)
            label = f"{index} {name}" + (f" {count}" if count else "")
            if tab.label.plain != label:
                tab.label = label
            tab.set_class(index == self.stage, "current")

    def can_toggle_auto(self):
        s = self.station
        return s.auto or bool(s.cfg and not s.config_error and not s.running and not s.batch
                              and not self.linking and not self.handoff and not self.follow_import)

    async def action_auto(self):
        if self.can_toggle_auto():
            self.station.set_auto(not self.station.auto)
            self.body_key = None
            self.leave_flow()
            if self.station.auto:
                self.stage = 1
            await self.redraw()

    def build_view(self):
        return (self.import_view, self.render_view, self.publish_view)[self.stage - 1]()

    def import_view(self):
        s, j = self.station, self.station.import_job
        if j:
            yield Readout(id="readout")
            if j.done:
                if j.error:
                    yield line(Text(j.error, RED))
                else:
                    yield line(f"{len(j.plan.clips)} clip(s) imported · "
                               + ("Copied clips erased" if j.plan.erase else "Originals kept"))
                    yield line(id="auto-progress", classes="muted")
            yield line(id="lanes")
            if j.done:
                yield Horizontal(secondary("Import another flight", "new-import"),
                                 button("Stop render", "stop-render"), classes="chips")
            else:
                yield button("Cancel import", "stop-import", classes="gap")
            return
        if s.config_error:
            yield line(Text(s.config_error, RED))
            yield button("Reload configuration", "reload", classes="gap")
            return
        many = len(s.clips) > 1 or any(c.imported for c in s.clips)
        with Vertical(id="import-layout"):
            with Horizontal(id="sources", classes="multiple" if many else ""):
                if s.card_root:
                    count = len(s.clips)
                    card = f"{count} clip" + ("" if count == 1 else "s") if s.card_loaded else "Reading…"
                else:
                    card = "Ejected" if s.card.lamp == "safe" else "No card"
                drone = (s.drone.short_detail or s.drone.detail if s.drone.lamp == "attention" else
                         f"Blackbox  {s.flash / 1e6:.1f} MB" if s.flash else "Empty" if s.port else "Optional")
                for name, icon, device, detail in (("SD", CARD, s.card, card), ("Drone", DRONE, s.drone, drone)):
                    lamp = self.device_lamp(name, device)
                    with Vertical(classes="source"):
                        if not many:
                            yield line(sprite(icon, lamp.plain.startswith("●")), classes="icon")
                        yield line(lamp.append("\n" + detail, OSD_WHITE), classes="source-info")
            if many:
                rows = [(str(c.path), self.clip_cells(c)) for c in s.clips]
                yield Rows(("", "Clip", "Time", "Size", "Status"), rows, id="clips", widths=(1, 24, 7, 10, 9))
            if not s.card_root and s.card.lamp != "safe" and s.card.detail != "Insert the DVR card":
                yield line(s.card.detail, classes="muted")
            with Horizontal(id="import-options"):
                yield Checkbox("Erase after verify", s.auto or s.erase, id="default-erase", compact=True,
                               disabled=s.auto or not s.cfg)
                yield Checkbox("Blackbox", bool(s.flash and (s.auto or s.download)), id="download",
                               disabled=s.auto or not s.flash, compact=True)

    @staticmethod
    def clip_cells(clip):
        return (checked(clip.selected), clip.name, duration(clip.seconds),
                f"{clip.size / 1e6:.0f} MB", "IMPORTED" if clip.imported else "NEW")

    def flight_name(self, record):
        name = record.display_name
        if record.clip:
            # Several video-only clips can share one timestamp. Keep the suffix visible in Publish.
            siblings = [r.name for r in self.station.recordings if r.display_name == name]
            if len(siblings) > 1 and record.name in siblings:
                return f"{name}·{siblings.index(record.name) + 1}"
        return name

    def render_rows(self):
        rows = []
        for r in self.render_queue:
            badge = Text("Link logs", AMBER) if r.status == Status.LINK else (
                "Blackbox" if r.source and r.source.logs else "Video only" if r.source else "Unknown")
            rows.append((r.name, (checked(r.selected) if r.status == Status.READY else "", self.flight_name(r),
                                  duration(r.clip.seconds if r.clip else None), badge,
                                  Text(r.status, RED) if r.status in (Status.FAILED, Status.PROBLEM) else r.status)))
        return rows

    def render_view(self):
        s, r = self.station, self.render_record
        if self.linking:
            yield self.link_view()
            return
        with Vertical(id="render-body"):
            if r and r.status == Status.RENDERING:
                yield line(self.flight_name(r), classes="section")
                yield line(id="pipeline")
                if self.show_preview(r):
                    yield RenderPreview(r, id="render-preview")
                elif r.trace:
                    yield SyncScope(r, id="sync-scope")
                yield Horizontal(button("Stop render", "stop-render"), *watch_buttons(r), classes="buttons")
                return
            if r:
                yield Rows(("", "Flight", "Time", "Telemetry", "Status"), self.render_rows(),
                           widths=(1, 32, 6, 10, 10), id="recordings")
            else:
                yield line("✓  Render queue empty", classes="muted")
            if r and r.status == Status.PROBLEM:
                yield line(Text(r.problem, RED))
            if r and r.status == Status.FAILED:
                yield line(id="pipeline")
                if r.sync_failed:
                    if s.can_link(r):
                        yield button("Link logs", "link")
                    yield button("Render without telemetry", "plain")
                yield from watch_buttons(r)
            if s.cfg:
                with Horizontal(id="render-options"):
                    yield select("default-panels", PANELS.keys(), s.panels_for())
                    yield Checkbox("Trim idle", s.trim_for(), id="default-trim", compact=True)
                    yield Checkbox("Render on import", s.auto_render, id="auto-render", compact=True)
                    yield button("Add tracks", "add-music", disabled="music" in s.working)
            if r and r.sync_error and r.trace:
                yield SyncScope(r, id="sync-scope")

    def link_rows(self):
        links = self.station.links
        if not links:
            return []
        names = [c.name for c in links.clips]
        rows = []
        for boot, logs in groupby(links.logs, key=lambda log: log.boot):
            rows.append((f"boot-{boot}", (Text(f"BOOT {boot}", "bold"), "", "", "")))
            for log in logs:
                linked = [(i, name) for i, name in enumerate(names) if name in log.clips]
                tag = Text("Unassigned", MUTED)
                if len(linked) == 1:
                    i, name = linked[0]
                    tag = Text(f"{i + 1}  {name}", CLIP_COLORS[i % len(CLIP_COLORS)])
                elif linked:
                    # Numbers only: the names are listed beside the table.
                    tag = Text("+").join(Text(str(i + 1), CLIP_COLORS[i % len(CLIP_COLORS)]) for i, _ in linked)
                rows.append((str(log.number), (str(log.number), duration(log.seconds), log.throttle, tag)))
        return rows

    def link_view(self):
        s = self.station
        left = [line("LINK LOGS", classes="section")]
        if s.links:
            for i, clip in enumerate(s.links.clips):
                left.append(line(Text(f"{i + 1}  {clip.name}  {duration(clip.seconds)}", CLIP_COLORS[i % len(CLIP_COLORS)])))
            left.append(line("Click or Space cycles. Digits assign the highlighted log or boot. "
                             "B gives it to all clips. X unassigns. U undoes the last change.", classes="muted gap"))
            if len(s.links.clips) > 9:
                left.append(line("Cycle with Space or click to reach clips after 9.", classes="muted"))
        if s.link_error:
            left.append(line(Text(s.link_error, RED), classes="gap"))
        elif "link" in s.working:
            left.append(line("Working on the logs…"))
        left.append(button("Back to render queue", "close-link", classes="gap"))
        rows = self.link_rows()
        right = [Rows(("Log", "Time", "Throttle", "Clip"), rows, id="logs", widths=(6, 5, 8, 15))] if rows else []
        return split(left, right, id="link-layout")

    def publish_view(self):
        s, r = self.station, self.publish_record
        if not s.cfg:
            yield line(s.config_error or "Loading configuration…")
            return
        if s.batch:
            yield line(f"Publishing {s.batch_total - len(s.batch) + 1} / {s.batch_total}  ·  {self.flight_name(r)}")
            if r.status == Status.PUBLISHING:
                yield line(id="pipeline")
            else:
                yield line("Preparing upload…")
            yield button("Stop publication", "stop-publish", classes="gap")
            return
        playlists = {"": "Choose a playlist", **s.playlists}
        if s.cfg.playlist_id:
            playlists.setdefault(s.cfg.playlist_id, s.playlist_label)
        with Horizontal(id="publish-options"):
            yield button(s.youtube.identity or "Sign in to YouTube", "authorize", disabled="account" in s.working)
            yield select("default-playlist", playlists, s.cfg.playlist_id or "")
            yield button("Templates", "templates")
        if not s.authorized:
            yield line(s.youtube.detail, classes="muted")
        if not r:
            if s.last_upload:
                yield line(Text(f"✓  {s.last_upload.record.title}", GREEN))
                yield Horizontal(secondary("Copy link", "copy"), button("Open", "open"), classes="chips")
            else:
                yield line("✓  Publish queue empty", classes="muted")
            return
        rows = [(item.name, (self.flight_name(item), item.status)) for item in self.publish_records]
        left = [Rows(("Flight", "Status"), rows, id="publish-list", widths=(22, 9))]
        if r.status == Status.RENDERED and not s.auto:
            left.append(button("Render again", "reroll"))
        left += watch_buttons(r)
        if r.status == Status.PUBLISHING:
            right = [line(s.text(r, True) or r.name, classes="section"), line(id="pipeline"),
                     button("Stop publication", "stop-publish", classes="gap")]
        else:
            right = []
            if r.status == Status.RESUME:
                right += [line(s.text(r, True)), line(f"Resume · {r.pending} pending.", classes="gap")]
            else:
                left.append(Thumbnail(r.image, id="preview-image"))
                if r.preview is None:
                    right.append(line(r.name, classes="section"))
                    right.append(line(id="preview-status", classes="muted"))
                else:
                    right += [
                        line(id="title-label"), Input(s.text(r, True), id="title", compact=True, select_on_focus=False),
                        button("Reset to template", "reset-title"),
                        line("VISIBILITY", classes="section"), select("visibility", VISIBILITIES, r.visibility),
                    ]
                    if r.review_number is not None:
                        right.append(line(Text(f"Flight number changed from {r.review_number} to {r.number}. "
                                               "Review your edits.", AMBER)))
                if r.preview:
                    right += [line(id="description-label"), TextArea(s.text(r, False), id="description", compact=True),
                              button("Reset to template", "reset-description")]
                if r.sidecar and r.sidecar.timeline:
                    left.append(line(id="timeline"))
            if r.publish and r.publish.error:
                right.append(line(Text(r.publish.error, RED), classes="gap"))
        yield split(left, right, id="publish-layout")

    def paint_rows(self, id, rows):
        table = self.query_one("#" + id, Rows)
        for row, cells in enumerate(rows):
            for col, (before, value) in enumerate(zip(table.get_row_at(row), cells)):
                if before != value:
                    table.update_cell_at(Coordinate(row, col), value, update_width=table.widths[col] is None)

    def paint_view(self):
        s = self.station
        if self.stage == 1:
            if j := s.import_job:
                self.paint_import(j)
            elif self.query_one_optional("#clips"):
                self.paint_rows("clips", [self.clip_cells(clip) for clip in s.clips])
        elif self.stage == 2:
            if self.linking:
                if self.query_one_optional("#logs"):
                    self.paint_rows("logs", [cells for _, cells in self.link_rows()])
                return
            r = self.render_record
            if self.query_one_optional("#recordings"):
                self.paint_rows("recordings", [cells for _, cells in self.render_rows()])
            if self.query_one_optional("#pipeline"):
                self.paint_pipeline(r.render)
            if scope := self.query_one_optional(SyncScope):
                self.paint_scope(scope, r)
            if preview := self.query_one_optional(RenderPreview):
                preview.paint()
            if add := self.query_one_optional("#add-music"):
                add.disabled = "music" in s.working
        elif self.stage == 3 and (r := self.publish_record):
            if ruler := self.query_one_optional("#timeline"):
                if ruler.size.width:
                    self.set_text("timeline", timeline(r.sidecar, ruler.size.width))
            if self.query_one_optional("#pipeline"):
                self.paint_pipeline(r.publish)
            if self.query_one_optional("#preview-status"):
                message = ("Sign in to load the flight number." if not s.authorized else
                           "Choose a playlist." if not s.cfg.playlist_id else
                           "Preview failed. Press G to retry." if s.preview_failed(r) else "Loading flight number…")
                self.set_text("preview-status", message)
            if self.query_one_optional("#title-label"):
                title, desc = s.text(r, True), s.text(r, False)
                for name, length, limit, edited, unit, error in (
                    ("title", len(title), TITLE_LIMIT, r.title is not None, "", metadata_error(title)),
                    ("description", len(desc.encode()), DESCRIPTION_LIMIT, r.description is not None, " bytes",
                     metadata_error(description=desc)),
                ):
                    number = f" · FLIGHT #{r.number}" if name == "title" else ""
                    label = Text(f"{name.upper()}  {length} / {limit}{unit}{number}", RED if error else MUTED)
                    if edited:
                        label.append("  edited", AMBER)
                    self.set_text(name + "-label", label)
                    self.query_one("#reset-" + name).display = edited

    def paint_scope(self, scope, record):
        scope.play(self.station.clock(), error=record.sync_error, synced=not record.sync_running)

    def paint_import(self, job):
        s = self.station
        safe = all(lane.phase == Phase.SAFE for lane in job.lanes.values())
        if job.done:
            readout = ("IMPORT FAILED", RED) if job.error else ("SAFE TO UNPLUG" if safe else "IMPORTED", GREEN)
        else:
            readout = (f"{job.percent}%" if job.percent is not None else "IMPORT", AMBER)
        self.query_one("#readout", Readout).show(*readout)
        if stop := self.query_one_optional("#stop-import"):
            stop.display = not s.erasing and not s.stopping
        if stop_render := self.query_one_optional("#stop-render"):
            active = s.imported_record(job, Status.QUEUED, Status.RENDERING)
            stop_render.display = bool(active and active.status == Status.RENDERING)
            if not job.error:
                self.set_text("auto-progress", f"RENDER  {active.display_name}" if active else "")
        lanes = self.query_one("#lanes")
        width = lanes.size.width or self.query_one("#view").content_region.width
        parts = []
        for lane in job.lanes.values():
            phase = lane.phase
            name = phase_name(lane.device, phase)
            part = Text(DEVICE_NAMES[lane.device], "bold").append(f"  {name}\n", PHASE_COLORS.get(phase, ""))
            percent = lane.meter.percent
            if percent is not None:
                bar = gauge(percent / 100, width)
                part.append_text(bar)
                if self.size.height >= 30:
                    part.append("\n").append_text(bar)
                part.append(f"\n{percent:>3}%  {lane.meter.amount / 1e6:.1f} / {lane.meter.total / 1e6:.1f} MB")
                if (not job.error and phase == Phase.COPYING) or lane.meter.amount == lane.meter.total:
                    part.append(transfer(lane.meter), MUTED)
            parts.append(part)
        self.set_text("lanes", Text("\n\n", no_wrap=True).join(parts))

    def paint_pipeline(self, job):
        # Step results fit on one line each. An error must stay readable in full.
        self.query_one("#pipeline").styles.text_wrap = "wrap" if job and job.error else "nowrap"
        if job and not job.done and self.stage == 2:
            step = job.step
            percent = step.meter.percent
            label = Text(step.name + "  ", AMBER)
            if percent is not None:
                label.append_text(gauge(percent / 100, min(52, self.size.width - 30), detail=f" {percent}%"))
            else:
                label.append(step.result)
            self.set_text("pipeline", label)
        else:
            self.set_text("pipeline", self.pipeline(job))

    @staticmethod
    def pipeline(job):
        if not job:
            return ""
        lines = []
        for step in job.steps:
            active = step is job.step
            if active and job.error:
                row = Text(f"× {step.name:<13} {job.error}", RED)
            elif active and not job.done:
                row = Text("› ", AMBER).append(f"{step.name:<13}")
                if step.meter.percent is not None:
                    row.append(f" {step.meter.percent:>3}%")
                    if step.name == "UPLOAD":
                        row.append(transfer(step.meter), MUTED)
                elif step.result:
                    row.append(f" {step.result}", MUTED)
            else:
                row = Text("✓ ", GREEN).append(f"{step.name:<13} {step.result}")
            lines.append(row)
        return Text("\n", no_wrap=True, overflow="ellipsis").join(lines)

    def go_state(self):
        s = self.station
        if s.stopping:
            return "WAITING FOR JOBS TO STOP", None
        if s.batch:
            return f"PUBLISHING  {s.batch_total - len(s.batch) + 1} / {s.batch_total}", None
        if s.auto:
            return (s.auto_wait or "AUTO READY") if not s.auto_job else "AUTO IN PROGRESS", None
        if self.stage == 1:
            if j := s.import_job:
                if not j.done:
                    return "IMPORT IN PROGRESS", None
                if not j.error:
                    return "GO TO RENDER", partial(self.show_stage, 2)
            plan = s.plan
            if not s.can_import:
                return "IMPORT", None
            return import_caption(s, plan), partial(self.begin_import, plan)
        if self.stage == 2:
            r = self.render_record
            if self.linking and s.links:
                return f"LINK {len(s.links.clips)} CLIPS", self.accept_links if "link" not in s.working else None
            if self.linking or (r and r.status == Status.LINK):
                return "LINK LOGS", self.open_links if s.can_link(r) else None
            selected = [rec for rec in self.render_queue if rec.selected and rec.status == Status.READY]
            if r and r.status == Status.FAILED:
                return "RETRY RENDER", partial(self.begin_render, [r])
            if selected and not s.config_error:
                count = len(selected)
                return f"RENDER {count} {'RECORDING' if count == 1 else 'RECORDINGS'}", partial(self.begin_render, selected)
            if any(x.status in (Status.RENDERING, Status.QUEUED) for x in s.recordings):
                return "RENDERING", None
            if self.render_target:
                return "GO TO PUBLISH", partial(self.go_to_publish, self.render_target)
            if self.render_queue:
                return "RENDER RECORDINGS", None
            return "GO TO IMPORT", partial(self.show_stage, 1)
        if not s.authorized:
            return "SIGN IN", self.sign_in if s.cfg and "account" not in s.working else None
        if not s.cfg.playlist_id:
            return "CHOOSE A PLAYLIST", None
        r = self.publish_record
        if not r:
            return "GO TO IMPORT", partial(self.show_stage, 1)
        if not s.can_publish(r):
            return "PUBLISH UNAVAILABLE", None
        if r.status == Status.RENDERED and r.preview is None:
            return ("RETRY PREVIEW", partial(s.retry_preview, r)) if s.preview_failed(r) else (
                "LOADING PUBLISH PREVIEW", None)
        records = self.publish_records
        if len(records) == 1 and r.status == Status.RESUME:
            return "RESUME PUBLISH", partial(s.start_batch, records)
        count = len(records)
        visibility = ", ".join(sorted({item.visibility.upper() for item in records if item.status == Status.RENDERED}))
        label = f"PUBLISH {count} VIDEO{'S' if count > 1 else ''}" + (f" · {visibility}" if visibility else "")
        if any(item.preview and metadata_error(s.text(item, True), s.text(item, False)) for item in records):
            return "CHECK VIDEO METADATA", None
        return label, partial(self.publish_videos, records)

    def context_actions(self):
        s, r = self.station, self.render_record
        actions = {}
        if self.stage == 1 and not s.auto and not s.import_job and (len(s.clips) > 1 or any(c.imported for c in s.clips)):
            actions.update(space=("Toggle", "toggle"), all=("Select all", "all"))
        if self.stage == 2 and self.linking and s.links and "link" not in s.working:
            actions.update(space=("Cycle assignment", "toggle"), b=("All clips", "every"),
                           x=("Unassign", "unassign"), u=("Undo", "undo"))
        if self.stage == 2 and r and not self.linking:
            if r.status == Status.READY:
                actions["space"] = ("Toggle", "toggle")
            if s.can_link(r):
                actions["k"] = ("Link logs", "link")
        if (self.stage == 3 and not s.auto and not s.batch and self.publish_record
                and self.publish_record.status == Status.RENDERED):
            actions["r"] = ("Render again", "reroll")
        if self.watched_record is not None:
            actions["v"] = ("Watch sync", "watch")
        if self.stage == 3 and not s.batch and s.cfg and not s.config_error:
            actions["t"] = ("Templates", "templates")
        if self.stage == 3 and not self.publish_record and s.last_upload:
            actions["o"] = ("Open", "open")
        return actions

    @property
    def watched_record(self):
        """The recording on screen, if its sync trace is still in memory."""
        record = (self.render_record if self.stage == 2 and not self.linking else
                  self.publish_record if self.stage == 3 else None)
        return record if record and record.trace else None

    def watch_sync(self):
        # The replay leaves the flow as it is: Publish opens once it closes, if the render has finished.
        if record := self.watched_record:
            self.push_screen(SyncReplay(record))

    def check_action(self, action, parameters):
        if isinstance(self.screen, ModalScreen):
            # Tab is an app action too. Dialogs need it to reach their buttons.
            return action in ("focus_next", "focus_previous")
        if self.station.stopping:
            return action == "log"
        if isinstance(self.focused, FIELDS) and action in ("stage", "go", "log", "help", "context", "auto"):
            return False
        if action == "leave":
            return isinstance(self.focused, FIELDS) or self.linking or self.escape_job() is not None
        if action == "stage":
            return self.linking or 1 <= parameters[0] <= len(STAGES)
        if action == "context":
            return any(parameters[0] == name for _, name in self.context_actions().values())
        return True

    async def action_stage(self, index):
        if self.linking:
            await self.assign_logs(index)
        else:
            await self.show_stage(index)

    async def show_stage(self, index):
        if self.station.auto_job:
            return
        if index != self.stage:
            self.leave_flow()
            if index == 1 and self.station.import_job and self.station.import_job.done and not self.station.auto:
                self.station.reset_import()
        self.stage, self.linking = index, False
        await self.redraw()

    async def go_to_publish(self, record):
        self.publish_focus = record.name
        await self.show_stage(3)

    async def action_go(self):
        if monotonic() < self.go_guard:
            return
        action = self.import_action if self.stage == 1 else self.go_state()[1]
        if action is None or self.station.stopping or self.station.auto or self.station.batch:
            return
        if self.stage == 3 and self.publish_record:
            self.publish_focus = self.publish_record.name
        result = action()
        if isawaitable(result):
            await result
        await self.redraw()

    async def stage_go(self, index):
        await self.show_stage(index)
        await self.action_go()

    def begin_import(self, plan):
        if self.station.start_import(plan):
            self.follow_import = True

    def begin_render(self, records):
        self.station.start_render(records)
        if records and records[0].status == Status.QUEUED:
            self.render_focus = self.handoff = records[0].name

    def accept_links(self):
        links = self.station.links
        if not links:
            return
        without_logs = [name for name, numbers in links.mapping if not numbers]

        def accept(yes):
            if yes:
                self.saving_links = self.station.accept_links()

        if without_logs:
            self.push_screen(Confirm("LINK LOGS", "Continue without logs for these clips?\n\n" + "\n".join(without_logs),
                                     "Save links"), accept)
        else:
            accept(True)

    def publish_videos(self, records):
        s = self.station
        current = next((r for r in records if r.status == Status.RENDERED and r.review_number is not None), None)
        if current is None:
            s.start_batch(records)
            return
        self.publish_focus = current.name
        if current.preview is None:  # tick loads the new number for the focused recording
            return
        copy = f"{s.text(current, True)}\nFlight #{current.number} · {current.visibility}\nCheck the new number."

        def reviewed(yes):
            if yes:
                current.review_number = None
                s.start_batch(records)
        self.push_screen(Confirm("REVIEW FLIGHT NUMBER", copy, "Publish queue"), reviewed)

    async def action_context(self, action):
        s = self.station
        if action == "toggle":
            table = self.query_one_optional(Rows)
            if table and table.row_count:
                await self.activate_row(table, table.cells[table.cursor_row][0])
        elif action == "all":
            selected = not all(c.selected for c in s.clips)
            for clip in s.clips:
                clip.selected = selected
        elif action == "link":
            await self.open_links()
        elif action == "watch":
            self.watch_sync()
        elif action == "reroll" and not s.auto:
            record = self.publish_record
            if record and record.status == Status.RENDERED and not s.conflict(record) and not s.batch:
                self.stage = 2
                record.panels, record.trim = s.panels_for(), s.trim_for()
                self.begin_render([record])
        elif action == "every":
            await self.assign_logs(ALL_CLIPS)
        elif action == "unassign":
            await self.assign_logs(0)
        elif action == "undo" and s.links:
            s.links.undo_assignment()
        elif action == "open" and s.last_upload:
            s.open(s.last_upload.link)
        elif action == "templates":
            record = self.publish_record or next((r for r in s.recordings if r.source), None)
            if record and s.cfg:
                self.leave_flow()
                self.push_screen(TemplateDialog(s, record), self.save_templates)
            else:
                self.notify("Import a recording to preview the templates.")
        await self.redraw()

    def save_templates(self, draft):
        if draft:
            self.station.change_config(title_template=draft.title, description_template=draft.description)

    async def open_links(self):
        if self.station.can_link(self.render_record):
            self.linking = True
            self.station.inspect_links(self.render_record)
            await self.redraw()

    async def assign_logs(self, digit=None):
        s = self.station
        if s.links and "link" not in s.working:
            table = self.query_one_optional("#logs", Rows)
            if table and table.row_count:
                s.links.assign(table.cells[table.cursor_row][0], digit)
                await self.redraw()

    def sign_in(self):
        self.leave_flow()
        self.station.account(sign_in=True)

    def action_log(self):
        self.log_open = not self.log_open
        self.query_one("#event-last").display = not self.log_open
        self.query_one("#event-log").display = self.log_open
        if self.log_open:
            self.paint_events(force=True)

    def paint_events(self, *, force=False):
        log = self.query_one("#event-log", RichLog)
        events, count = self.station.events, self.station.event_count
        first = max(0, len(events) - (count - self.log_count))
        follow = force or log.is_vertical_scroll_end
        for message in islice(events, first, None):
            log.write(message)
        if follow:
            self.call_after_refresh(log.scroll_end, animate=False)
        self.log_count = count

    def action_help(self):
        self.leave_flow()
        self.push_screen(Confirm("GROUND STATION KEYS",
                                 "1–3  Switch stages\nA  Auto: verify, erase clips + flash, render and publish publicly\nG  GO for this stage\nL  Open or close the job log\n"
                                 "Tab / Shift+Tab  Move focus\nArrows  Move through rows or choices\n"
                                 "Ctrl+A  Select all clips\nSpace  Toggle a row\nV  Watch the sync of a render\nB  Give a log to all clips\nEsc  Leave a field, go back or stop the current job\n"
                                 "Ctrl+P  Commands\nCtrl+Q  Quit", cancel=False))

    def action_quit(self):
        s = self.station
        if s.erasing:
            self.notify("Wait for the erase to finish before quitting.", severity="warning")
        elif s.running:
            copy = ("Cancel the import and quit after the workers stop?" if s.importing
                    else "Stop the running jobs and quit after the workers finish?")
            self.push_screen(Confirm("QUIT GROUND STATION", copy, "Stop and quit"),
                             self.confirm_quit)
        else:
            self.confirm_quit(True)

    def confirm_quit(self, accepted):
        if accepted and not self.station.request_shutdown():
            self.notify("Wait for the erase to finish before quitting.", severity="warning")

    def confirm_stop(self, what):
        s = self.station
        cancel = {"import": s.stop_import, "render": s.stop_render, "publication": s.stop_publish}[what]
        auto = s.auto

        def stop(yes):
            if not yes:
                return
            self.leave_flow()
            if auto:
                s.stop_flow()
            if cancel() is False:
                self.notify("Wait for the erase to finish.", severity="warning")
            elif auto:
                # Auto may have reached its next step while this dialog was open.
                s.stop_render()
                s.stop_publish()

        self.push_screen(Confirm(f"STOP {what.upper()}", f"Stop the running {what}?", "Stop"), stop)

    def escape_job(self):
        s = self.station
        if self.stage == 1 and (job := s.import_job):
            if not job.done and not s.erasing:
                return "import"
            if s.imported_record(job, Status.RENDERING):
                return "render"
        if self.stage == 2 and any(r.status == Status.RENDERING for r in s.recordings):
            return "render"
        if self.stage == 3 and (s.batch or s.active(Status.PUBLISHING)):
            return "publication"
        return None

    async def action_leave(self):
        if isinstance(self.focused, FIELDS):
            (self.query_one_optional(Rows) or self.query_one("#go")).focus(scroll_visible=False)
        elif self.linking:
            self.linking = False
            self.leave_flow()
            await self.redraw()
        elif what := self.escape_job():
            self.confirm_stop(what)

    @on(DataTable.RowHighlighted)
    async def row_highlighted(self, event):
        table = event.data_table
        key = event.row_key.value
        if (table is self.query_one_optional(Rows) and table.clicked_column is None
                and table.cursor_row == event.cursor_row and key):
            if table.id == "recordings" and key != getattr(self.render_record, "name", None):
                self.leave_flow()
                self.render_focus = key
                await self.redraw()
            elif table.id == "publish-list" and key != getattr(self.publish_record, "name", None):
                self.publish_focus = key
                await self.redraw()

    @on(DataTable.RowSelected)
    async def row_selected(self, event):
        if event.data_table is self.query_one_optional(Rows):
            await self.activate_row(event.data_table, event.row_key.value)

    async def activate_row(self, table, key):
        s = self.station
        column, table.clicked_column = table.clicked_column, None
        if table.id == "clips" and not s.auto:
            clip = next((c for c in s.clips if str(c.path) == key), None)
            if clip:
                clip.selected = not clip.selected
        elif table.id == "logs":
            await self.assign_logs()
        elif table.id == "recordings" and key:
            self.leave_flow()
            self.render_focus = key
            r = self.render_record
            if column is not None and table.headings[column] == "Telemetry" and s.can_link(r):
                await self.open_links()
            elif r.status == Status.READY:
                r.selected = not r.selected
        elif table.id == "publish-list" and key:
            self.publish_focus = key
        await self.redraw()

    @on(Button.Pressed)
    async def pressed(self, event):
        name, s = event.button.id, self.station
        if s.stopping:
            return
        if name.startswith("stage-"):
            await self.show_stage(int(name[-1]))
        elif name == "go":
            await self.action_go()
        elif name == "auto":
            await self.action_auto()
        elif name in ("templates", "link", "open", "reroll"):
            await self.action_context(name)
        elif name == "watch-sync":
            self.watch_sync()
        elif name == "authorize":
            self.sign_in()
        elif name == "add-music":
            s.add_music()
        elif name == "new-import":
            s.reset_import()
            self.leave_flow()
        elif name == "close-link":
            self.linking = False
            self.leave_flow()
        elif name == "plain":
            r = self.render_record
            r.panels = "Off"
            self.begin_render([r])
        elif name in ("reset-title", "reset-description"):
            setattr(self.publish_record, name.removeprefix("reset-"), None)
            self.body_key = None
        elif name.startswith("stop-"):
            self.confirm_stop(name.removeprefix("stop-").replace("publish", "publication"))
        elif name == "copy":
            self.copy_to_clipboard(s.last_upload.link)
            self.notify("Link copied.")
        elif name == "reload":
            s.reload()
        await self.redraw()

    @on(Checkbox.Changed)
    def checkbox(self, event):
        if not event.control.is_mounted:
            return
        s, name = self.station, event.checkbox.id
        if name == "default-trim":
            s.change_config(trim_idle=event.value)
        elif name == "default-erase" and not s.auto:
            s.erase = event.value
            s.change_config(import_erase=event.value)
        elif name == "download" and not s.auto:
            s.download = event.value
        elif name == "auto-render":
            s.auto_render = event.value

    @on(Select.Changed)
    def selected(self, event):
        name, s, value = event.select.id, self.station, event.value
        if not event.control.is_mounted or not isinstance(value, str):
            return
        if name == "default-playlist":
            s.change_config(playlist_id=value or None)
        elif name == "default-panels":
            s.change_config(overlay_style=PANELS[value])
        elif name == "visibility" and self.publish_record:
            self.publish_record.visibility = value

    @on(Input.Changed)
    @on(TextArea.Changed)
    def edited(self, event):
        widget = event.control
        if isinstance(self.screen, ModalScreen) or not widget.is_mounted:
            return
        if widget.id in ("title", "description") and (r := self.publish_record):
            value = widget.value if isinstance(widget, Input) else widget.text
            if value != self.station.text(r, widget.id == "title"):
                setattr(r, widget.id, value)
