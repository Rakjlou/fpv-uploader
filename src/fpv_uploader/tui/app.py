"""Present the station as four fixed stages and keep job state out of the views."""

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
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import Button, DataTable, Footer, Input, RichLog, Select, Static, TextArea

from ..config import DESCRIPTION_LIMIT, TITLE_LIMIT
from ..console import format_clock
from ..errors import FpvError
from ..importer import Device as ImportDevice, Phase
from .model import ALL_CLIPS, PANELS, VISIBILITIES, Status, Templates, metadata_error
from .scope import SyncReplay, SyncScope
from .station import EVENT_LIMIT, Station
from .widgets import (AMBER, CLIP_COLORS, GREEN, MUTED, OSD_WHITE, RED, SURFACE,
                      Checkbox, Readout, Rows, Thumbnail, checked, timeline)

STAGES = ("IMPORT", "RENDER", "PUBLISH", "SETUP")
LAMPS = {
    "absent": (MUTED, "○", "Absent"),
    "ready": (OSD_WHITE, "●", "Ready"),
    "attention": (AMBER, "●", "Attention"),
    "busy": (RED, "●", "Busy - do not unplug"),
    "safe": (GREEN, "●", "Safe to unplug"),
}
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


def gauge(fraction, width, color=AMBER, glyphs="█░", detail=""):
    done = min(width, round(fraction * width))
    return Text(glyphs[0] * done, color).append(glyphs[1] * (width - done) + detail, MUTED)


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

    def __init__(self, title, copy, accept="Close", cancel=True, *, focus_cancel=False):
        super().__init__()
        self.focus_cancel = focus_cancel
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
        self.query_one("#cancel" if self.focus_cancel else "#confirm").focus()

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
        Binding("l", "log", "Log"),
        Binding("question_mark", "help", "Help", key_display="?"),
        Binding("ctrl+q,ctrl+c", "quit", "Quit", priority=True),
        Binding("escape", "leave", show=False, priority=True),
        *(Binding(key, f"context('{action}')", label) for key, label, action in (
            ("space", "Toggle", "toggle"), ("a", "All", "all"), ("k", "Link logs", "link"),
            ("r", "Reroll", "reroll"), ("x", "Unassign", "unassign"), ("u", "Undo", "undo"),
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
        self.import_action = None
        self.handoff = None
        self.go_guard = 0.0
        self.body_key = None

    def compose(self):
        yield Horizontal(*(line(id=f"device-{n}") for n in range(3)), id="devices")
        yield Horizontal(*(button(name, f"stage-{i}") for i, name in enumerate(STAGES, 1)), id="stages")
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
        s.tick()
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
        if self.follow_import and job and job.folders and self.stage in (1, 2):
            target = next((r for r in s.recordings if r.folder in job.folders and s.can_link(r)), None)
            if self.stage == 1 and target:
                self.stage, self.linking, self.render_focus = 2, True, target.name
                self.go_guard = monotonic() + GO_GUARD_SECONDS
                s.inspect_links(target)
            elif job.auto_render and (record := self.imported_record(job, Status.RENDERED)):
                self.open_publish(record)
        if self.handoff:
            record = s.get(self.handoff)
            if record is None or record.status == Status.FAILED:
                self.handoff = None
            elif record.status == Status.RENDERED:
                self.open_publish(record)
        if self.stage == 3:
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
        return (self.station.get(self.render_focus)
                or next((r for r in queue if r.status == Status.RENDERING), queue[0] if queue else None))

    @property
    def render_target(self):
        return next((r for r in self.publish_records if r.status in (Status.RENDERED, Status.RESUME)), None)

    def imported_record(self, job, *statuses):
        return next((r for r in self.station.recordings if r.source and r.source.folder in job.folders
                     and r.status in statuses), None)

    @property
    def publish_records(self):
        records = self.station.recordings
        return [r for r in records if r.status in (Status.RENDERED, Status.PUBLISHING, Status.RESUME)] + sorted(
            (r for r in records if r.status == Status.PUBLISHED), key=lambda r: r.number, reverse=True
        )

    @property
    def publish_record(self):
        records = self.publish_records
        return next((r for r in records if r.name == self.publish_focus), records[0] if records else None)

    def layout_key(self):
        s = self.station
        if self.stage == 1:
            j = s.import_job
            if j:
                return (1, id(j), j.done)
            return (1, tuple(c.path for c in s.clips), s.drone.lamp, s.flash,
                    s.drone.detail, bool(s.card_root), s.erase, s.config_error)
        if self.stage == 2:
            if self.linking:
                return (2, "link", id(s.links), s.link_error, "link" in s.working)
            r = self.render_record
            return (2, tuple((record.name, record.status) for record in s.recordings), r.name if r else None,
                    bool(r and r.source and r.source.logs), r.sync_failed if r else False, self.size.width,
                    bool(r and r.trace))
        if self.stage == 3:
            r = self.publish_record
            return (3, tuple((record.name, record.status) for record in self.publish_records),
                    r.name if r else None, id(r.preview) if r else None, id(r.image) if r else None,
                    s.authorized, s.playlist_label, s.youtube.detail, r.pending if r else None,
                    bool(r and r.trace))
        cfg = s.cfg
        return (4, s.youtube.detail, tuple(s.playlists.items()), tuple(s.folders.items()), s.config_error,
                (cfg.playlist_id, cfg.overlay_style, cfg.trim_idle, cfg.import_erase) if cfg else ())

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
            old = self.query_one_optional(Rows)
            old_row = old.cursor_row if old else 0
            old_id = old.id if old else None
            await view.remove_children()
            if not self.is_running:
                return
            await view.mount(*self.build_view())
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
        self.set_text("event-last", s.events[-1])
        if self.log_open and self.log_count != s.event_count:
            self.paint_events()
        self.paint_view()

    def paint_header(self):
        s = self.station
        devices = ((ImportDevice.DRONE, s.drone), (ImportDevice.CARD, s.card), (None, s.youtube))
        for i, (kind, device) in enumerate(devices):
            color, lamp, status = LAMPS[device.lamp]
            pulse = device.lamp == "busy" and self.animation_level != "none" and int(monotonic() * 2) % 4 == 3
            block = Text(lamp, "#A23632" if pulse else color).append(f" {DEVICE_NAMES.get(kind, 'YOUTUBE')}", "bold")
            if device.identity:
                block.append(f"  {device.identity}")
            block.append(f"\n{status}\n", color)
            detail = phase_name(kind, device.phase) if device.phase else device.short_detail or device.detail
            width = 8 if self.size.width >= 100 else 5
            if device is s.drone and s.flash_total and device.lamp in ("ready", "safe", "busy"):
                detail = f" {s.flash / 1e6:.1f} / {s.flash_total / 1e6:.0f} MB"
                block.append("flash ", MUTED).append_text(gauge(s.flash / s.flash_total, width, color, "▰▱", detail))
            elif device is s.card and s.card_root and device.lamp != "attention":
                used = sum(c.size for c in s.clips)
                if s.card_total:
                    detail = f" {used / 1e9:.1f} / {s.card_total / 1e9:.0f} GB"
                    block.append("card ", MUTED).append_text(gauge(used / s.card_total, width, color, "▰▱", detail))
                else:
                    block.append(f"{used / 1e6:.0f} MB of clips", MUTED)
            else:
                block.append(detail, MUTED)
            block.no_wrap = True
            block.overflow = "ellipsis"
            self.set_text(f"device-{i}", block)
        active, upload = s.active(Status.RENDERING), s.active(Status.PUBLISHING)
        j = s.import_job
        clips = len(s.plan.clips) if j is None else 0
        import_label = f"{clips} {'clip' if clips == 1 else 'clips'}"
        if j:
            import_label = ("retry" if j.error else "done") if j.done else (
                f"{j.percent}%" if j.percent is not None else "running")
        ready = sum(r.status in (Status.READY, Status.QUEUED, Status.FAILED, Status.LINK) for r in s.recordings)
        rendered = sum(r.status in (Status.RENDERED, Status.RESUME) for r in s.recordings)
        counts = (import_label, self.job_label(active.render if active else None, f"{ready} ready", "Running"),
                  self.job_label(upload.publish if upload else None, f"{rendered} ready", "Working"), "Ready" if s.authorized else "Sign in")
        for index, (name, count) in enumerate(zip(STAGES, counts), 1):
            tab = self.query_one(f"#stage-{index}", Button)
            label = f"{index} {name}  {count}"
            if tab.label.plain != label:
                tab.label = label
            tab.set_class(index == self.stage, "current")

    @staticmethod
    def job_label(job, idle, active):
        if not job:
            return idle
        return active if job.percent is None else f"{job.percent}%"

    def build_view(self):
        return (self.import_view, self.render_view, self.publish_view, self.setup_view)[self.stage - 1]()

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
        rows = [(str(c.path), self.clip_cells(c)) for c in s.clips]
        clips = (Rows(("", "Clip", "Time", "Size", "Status"), rows, id="clips", widths=(1, 15, 5, 6, 8)) if rows else
                 line(s.card.detail if not s.card_root else
                      "No clips on the card." if s.card_loaded else "Checking card clips…"))
        left = [line("CARD CLIPS", classes="section"), clips]
        if s.config_error:
            left.append(line(Text(s.config_error, RED)))
            left.append(button("Reload configuration", "reload", classes="gap"))
        right = [line("FLIGHT DATA", classes="section")]
        if s.drone.lamp == "attention":
            right.append(line(phase_name(ImportDevice.DRONE, s.drone.phase) if s.drone.phase else s.drone.detail))
        elif s.flash:
            right.append(Checkbox(f"Download blackbox ({s.flash / 1e6:.1f} MB)", s.download,
                                  id="download", compact=True))
        else:
            right.append(line("Plug in the drone by USB." if not s.port else "No blackbox data available."))
        right.extend([
            line("WHEN VERIFIED", classes="section gap"),
            select("erase", ("Erase the originals", "Keep originals"),
                   "Erase the originals" if s.erase else "Keep originals"),
            Checkbox("Render as soon as imported", s.auto_render, id="auto-render", compact=True, classes="gap"),
            line("Nothing is erased before every copy is verified. The drone keeps its blackbox if new clips stay on the card.", classes="muted gap"),
        ])
        yield split(left, right, id="import-layout")

    @staticmethod
    def clip_cells(clip):
        return (checked(clip.selected), clip.name, duration(clip.seconds),
                f"{clip.size / 1e6:.0f} MB", "IMPORTED" if clip.imported else "NEW")

    def render_rows(self, headings):
        rows = []
        finished = [r for r in self.station.recordings if r.render_done]
        for done, group in enumerate((self.render_queue, finished)):
            if done and group:
                rows.append(("", tuple(Text("DONE", "bold") if name == "Recording" else "" for name in headings)))
            for r in group:
                status = r.status
                if status == Status.RENDERING and r.render.percent is not None:
                    status = f"Rendering {r.render.percent}%"
                elif status == Status.PUBLISHED:
                    status = f"Published #{r.number}"
                badge = Text("LINK LOGS", AMBER) if r.status == Status.LINK else (
                    "Blackbox" if r.source and r.source.logs else "—")
                values = {"": checked(r.selected) if r.status == Status.READY else "", "Recording": r.display_name,
                          "Time": duration(r.clip.seconds if r.clip else None), "Telemetry": badge if not done else "",
                          "Status": Text(status, RED) if r.status in (Status.FAILED, Status.PROBLEM) else status}
                rows.append((r.name, tuple(values[name] for name in headings)))
        return rows

    def render_view(self):
        s, r = self.station, self.render_record
        if self.linking:
            yield self.link_view()
            return
        left, right = [], []
        if s.recordings:
            columns = {"": 1, "Recording": 14, "Time": 5, "Telemetry": 9, "Status": 15}
            if self.size.width < 100 and r and (r.render or r.render_done):
                del columns["Time"]
                del columns["Telemetry"]
                columns["Recording"] = 12
            elif self.size.width >= 100:
                del columns["Time"]
            left += [line("RENDER QUEUE", classes="section"),
                     Rows(tuple(columns), self.render_rows(columns), widths=tuple(columns.values()), id="recordings")]
        if not r:
            right.append(line("Nothing to render."))
            target = self.render_target
            right.append(line(f"{target.display_name} is ready to publish." if target else "Import a flight to start.",
                              classes="muted"))
        elif r.status == Status.PROBLEM:
            right += [line(r.name, classes="section"), line(Text(r.problem, RED))]
        elif r.status == Status.LINK:
            right += [line(r.name, classes="section"), button("Link logs", "link", classes="gap")]
        elif r.status == Status.RENDERING:
            buttons = [secondary("Stop render", "stop-render"), *watch_buttons(r)]
            right += [line(r.name, classes="section"), line(id="pipeline"),
                      Horizontal(*buttons, classes="buttons")]
        elif r.status == Status.FAILED:
            right += [line(r.name, classes="section"), line(id="pipeline")]
            if r.sync_failed:
                if s.can_link(r):
                    right.append(button("Link logs", "link", classes="gap"))
                right.append(button("Render without telemetry", "plain"))
            right += watch_buttons(r)
        elif r.render_done:
            right += [line("RENDER REPORT", classes="section"), line(r.name, classes="muted")]
            if r.sidecar:
                right += [line("SOUNDTRACK", classes="section gap"),
                          line("\n".join(f"{track.title} — {track.artist}" for track in r.sidecar.tracks))]
                if r.status == Status.RENDERED:
                    right.append(button("Reroll soundtrack (render again)", "reroll", classes="gap"))
            right += watch_buttons(r)
            if r.render:
                right.append(line(id="pipeline", classes="gap"))
        else:
            right.append(line(r.name, classes="muted"))
            if r.source and r.source.logs:
                right += [line("TELEMETRY PANELS", classes="section"), select("panels", PANELS.keys(), s.panels_for(r)),
                          Checkbox("Trim idle phases", s.trim_for(r), id="trim", compact=True)]
            right += [line("SOUNDTRACK", classes="section gap"), line("Picked during render.", classes="muted")]
        body = [split(left, right, id="render-layout")] if left else right
        if self.shows_scope(r):
            body.append(SyncScope(r, id="sync-scope"))
        if r and r.sidecar and r.sidecar.timeline:
            body.append(line(id="timeline"))
        narrow_idle = not r or r.status in (Status.READY, Status.QUEUED, Status.LINK, Status.PROBLEM)
        yield Vertical(*body, id="render-body", classes="render-idle" if narrow_idle else None)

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
        if not r:
            yield line("No rendered videos ready to publish.")
            return
        rows = []
        for live, records in groupby(self.publish_records, key=lambda record: record.status == Status.PUBLISHED):
            if live:
                rows.append(("", (Text("PUBLISHED", "bold"), "")))
            rows.extend((r.name, (r.display_name, f"Live #{r.number}" if live else r.status)) for r in records)
        left = [line("READY TO PUBLISH", classes="section"),
                Rows(("Recording", "Status"), rows, id="publish-list", widths=(15, 12))]
        left += watch_buttons(r)
        if r.status == Status.PUBLISHED:
            right = [Readout("LIVE", GREEN), line(s.text(r, True)), line(r.link, classes="gap"),
                     Horizontal(secondary("Copy link", "copy"), button("Open", "open"), classes="chips")]
        elif r.status == Status.PUBLISHING:
            right = [line(s.text(r, True) or r.name, classes="section"), line(id="pipeline"),
                     button("Stop publication", "stop-publish", classes="gap")]
        else:
            right = []
            if not s.authorized:
                right.append(button("Sign in to YouTube", "authorize", disabled="account" in s.working))
            if r.status == Status.RESUME:
                right += [line(s.text(r, True)), line(f"Resume · {r.pending} pending.", classes="gap"),
                          line("PLAYLIST", classes="section"), line(s.playlist_label)]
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
                right += [line("PLAYLIST", classes="section"), line(s.playlist_label)]
                if r.preview:
                    right += [line(id="description-label"), TextArea(s.text(r, False), id="description", compact=True),
                              button("Reset to template", "reset-description")]
                right.append(button("Templates", "templates"))
            if r.publish and r.publish.error:
                right.append(line(Text(r.publish.error, RED), classes="gap"))
        yield split(left, right, id="publish-layout")

    def setup_view(self):
        s = self.station
        if s.config_error:
            yield line(Text(s.config_error, RED))
            yield button("Reload configuration", "reload", classes="gap")
            return
        if s.cfg is None:
            yield line("Loading configuration…")
            return
        playlists = {"": "Choose a playlist", **s.playlists}
        if s.cfg.playlist_id:
            playlists.setdefault(s.cfg.playlist_id, s.playlist_label)
        yield split([
            line("YOUTUBE ACCOUNT", classes="section"),
            line(s.youtube.identity or s.youtube.detail),
            button("Sign in to YouTube", "authorize", disabled="account" in s.working),
            line("PLAYLIST", classes="section gap"),
            select("default-playlist", playlists, s.cfg.playlist_id or ""),
            button("Templates", "templates"),
            line("MUSIC LIBRARY", classes="section gap"),
            button("Add new tracks", "add-music", disabled="music" in s.working),
        ], [
            line("DEFAULTS", classes="section"), select("default-panels", PANELS.keys(), s.panels_for()),
            Checkbox("Trim idle phases", s.trim_for(), id="default-trim", compact=True),
            Checkbox("Erase originals after verification", s.cfg.import_erase, id="default-erase", compact=True),
            line("FOLDERS", classes="section gap"),
            *(widget for i, (name, value) in enumerate(s.folders.items()) for widget in
              (line(name, classes="muted"), button(str(value), f"folder-{i}", classes="folder",
                                                  tooltip=str(value)))),
        ], id="setup-layout")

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
            if table := self.query_one_optional("#recordings", Rows):
                self.paint_rows("recordings", [cells for _, cells in self.render_rows(table.headings)])
            if self.query_one_optional("#pipeline"):
                self.paint_pipeline(r.render)
            if scope := self.query_one_optional(SyncScope):
                self.paint_scope(scope, r)
            if ruler := self.query_one_optional("#timeline"):
                if ruler.size.width:
                    self.set_text("timeline", timeline(r.sidecar, ruler.size.width))
        elif self.stage == 3 and (r := self.publish_record):
            if self.query_one_optional("#pipeline"):
                self.paint_pipeline(r.publish)
            if self.query_one_optional("#preview-status"):
                message = ("Sign in to load the flight number." if not s.authorized else
                           "Choose a playlist in Setup." if not s.cfg.playlist_id else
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
        elif self.stage == 4:
            if button := self.query_one_optional("#add-music", Button):
                button.disabled = "music" in s.working
            if button := self.query_one_optional("#authorize", Button):
                button.disabled = "account" in s.working

    @staticmethod
    def shows_scope(record):
        return bool(record and record.trace and (record.status == Status.RENDERING or record.sync_error))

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
            active = self.imported_record(job, Status.QUEUED, Status.RENDERING)
            stop_render.display = bool(active and active.status == Status.RENDERING)
            if not job.error:
                self.set_text("auto-progress", f"RENDER  {active.display_name}  "
                              f"{self.job_label(active.render, 'Queued', 'Running')}" if active else "")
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
        if self.stage == 1:
            if j := s.import_job:
                if not j.done:
                    return "IMPORT IN PROGRESS", None
                if not j.error:
                    return "GO TO RENDER", partial(self.show_stage, 2)
            plan = s.plan
            return import_caption(s, plan), partial(self.begin_import, plan) if s.can_import else None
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
        if self.stage == 3:
            r = self.publish_record
            if not r:
                return "PUBLISH VIDEO", None
            if r.status == Status.PUBLISHED:
                if self.render_target:
                    return "NEXT VIDEO", partial(self.open_publish, self.render_target)
                return "OPEN VIDEO", partial(s.open, r.link)
            if r.status == Status.PUBLISHING:
                return "PUBLISHING", None
            if not s.authorized:
                return "SIGN IN", self.sign_in if "account" not in s.working else None
            if not s.cfg.playlist_id:
                return "CHOOSE A PLAYLIST", partial(self.show_stage, 4)
            if not s.can_publish(r):
                return "PUBLISH UNAVAILABLE", None
            if r.status == Status.RESUME:
                return "RESUME PUBLISH", partial(s.start_publish, r)
            if r.preview is None:
                return ("RETRY PREVIEW", partial(s.retry_preview, r)) if s.preview_failed(r) else (
                    "LOADING PUBLISH PREVIEW", None)
            error = metadata_error(s.text(r, True), s.text(r, False))
            return f"PUBLISH 1 VIDEO - {r.visibility.upper()}", None if error else partial(self.publish_video, r)
        if not s.authorized:
            return "SIGN IN", self.sign_in if s.cfg and "account" not in s.working else None
        return "GO TO IMPORT", partial(self.show_stage, 1)

    def context_actions(self):
        s, r = self.station, self.render_record
        actions = {}
        if self.stage == 1 and not s.import_job and s.clips:
            actions.update(space=("Toggle", "toggle"), a=("Select all", "all"))
        if self.stage == 2 and self.linking and s.links and "link" not in s.working:
            actions.update(space=("Cycle assignment", "toggle"), b=("All clips", "every"),
                           x=("Unassign", "unassign"), u=("Undo", "undo"))
        if self.stage == 2 and r and not self.linking:
            if r.status == Status.READY:
                actions["space"] = ("Toggle", "toggle")
            if s.can_link(r):
                actions["k"] = ("Link logs", "link")
            if r.status == Status.RENDERED:
                actions["r"] = ("Reroll soundtrack", "reroll")
        if self.watched_record is not None:
            actions["v"] = ("Watch sync", "watch")
        if self.stage in (3, 4) and s.cfg and not s.config_error:
            actions["t"] = ("Templates", "templates")
        if self.stage == 4 or (self.stage == 3 and self.publish_record and self.publish_record.link):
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
        if isinstance(self.focused, FIELDS) and action in ("stage", "go", "log", "help", "context"):
            return False
        if action == "leave":
            return isinstance(self.focused, FIELDS) or self.linking or self.escape_job() is not None
        if action == "stage":
            return self.linking or 1 <= parameters[0] <= 4
        if action == "context":
            return any(parameters[0] == name for _, name in self.context_actions().values())
        return True

    async def action_stage(self, index):
        if self.linking:
            await self.assign_logs(index)
        else:
            await self.show_stage(index)

    async def show_stage(self, index):
        if index != self.stage:
            self.leave_flow()
            if index == 2 and self.render_record and self.render_record.render_done:
                self.render_focus = ""
        self.stage, self.linking = index, False
        await self.redraw()

    async def go_to_publish(self, record):
        self.publish_focus = record.name
        await self.show_stage(3)

    async def action_go(self):
        if monotonic() < self.go_guard:
            return
        action = self.import_action if self.stage == 1 else self.go_state()[1]
        if action is None or self.station.stopping:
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
                                     "Save links", focus_cancel=True), accept)
        else:
            accept(True)

    def publish_video(self, recording):
        s = self.station
        public = recording.visibility == "Public"
        if public or recording.review_number is not None:
            title = s.text(recording, True)
            copy = f"{title}\n\nFlight #{recording.number} · {recording.visibility}\n{s.playlist_label}"
            if s.youtube.identity:
                copy += f" · {s.youtube.identity}"
            if public and s.cfg.notify_subscribers:
                copy += "\nSubscribers are notified."
            if recording.review_number is not None:
                copy += f"\nReview the new flight number and confirm that the text is correct for #{recording.number}."
            self.push_screen(Confirm("PUBLISH TO YOUTUBE", copy, "Publish",
                                     focus_cancel=recording.review_number is not None),
                             lambda yes: s.start_publish(recording) if yes else None)
        else:
            s.start_publish(recording)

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
        elif action == "reroll":
            self.push_screen(Confirm("REROLL SOUNDTRACK", "Render this recording again to pick its soundtrack?",
                                     "Render again", focus_cancel=True),
                             lambda yes: self.begin_render([self.render_record]) if yes else None)
        elif action == "every":
            await self.assign_logs(ALL_CLIPS)
        elif action == "unassign":
            await self.assign_logs(0)
        elif action == "undo" and s.links:
            s.links.undo_assignment()
        elif action == "open":
            if self.stage == 4 and (getattr(self.focused, "id", None) or "").startswith("folder-"):
                self.open_folder(self.focused.id)
            elif self.stage == 3 and self.publish_record and self.publish_record.link:
                s.open(self.publish_record.link)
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

    def open_folder(self, id):
        self.station.open(list(self.station.folders.values())[int(id.removeprefix("folder-"))])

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
                                 "1–4  Switch stages\nG  GO for this stage\nL  Open or close the job log\n"
                                 "Tab / Shift+Tab  Move focus\nArrows  Move through rows or choices\n"
                                 "Space  Toggle a row\nV  Watch the sync of a render\nB  Give a log to all clips\nEsc  Leave a field, go back or stop the current job\n"
                                 "Ctrl+P  Commands\nCtrl+Q  Quit", cancel=False))

    def action_quit(self):
        s = self.station
        if s.erasing:
            self.notify("Wait for the erase to finish before quitting.", severity="warning")
        elif s.running:
            copy = ("Cancel the import and quit after the workers stop?" if s.importing
                    else "Stop the running jobs and quit after the workers finish?")
            self.push_screen(Confirm("QUIT GROUND STATION", copy, "Stop and quit", focus_cancel=True),
                             self.confirm_quit)
        else:
            self.confirm_quit(True)

    def confirm_quit(self, accepted):
        if accepted and not self.station.request_shutdown():
            self.notify("Wait for the erase to finish before quitting.", severity="warning")

    def confirm_stop(self, what):
        s = self.station
        cancel = {"import": s.stop_import, "render": s.stop_render, "publication": s.stop_publish}[what]

        def stop(yes):
            if yes:
                self.leave_flow()
                if cancel() is False:
                    self.notify("Wait for the erase to finish.", severity="warning")

        self.push_screen(Confirm(f"STOP {what.upper()}", f"Stop the running {what}?", "Stop", focus_cancel=True), stop)

    def escape_job(self):
        s = self.station
        if self.stage == 1 and (job := s.import_job):
            if not job.done and not s.erasing:
                return "import"
            if self.imported_record(job, Status.RENDERING):
                return "render"
        if self.stage == 2 and any(r.status == Status.RENDERING for r in s.recordings):
            return "render"
        if self.stage == 3 and self.publish_record and self.publish_record.status == Status.PUBLISHING:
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
        if table.id == "clips":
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
            self.copy_to_clipboard(self.publish_record.link)
            self.notify("Link copied.")
        elif name.startswith("folder-"):
            self.open_folder(name)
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
        elif name == "default-erase":
            s.change_config(import_erase=event.value)
        elif name == "trim" and self.render_record and s.trim_for(self.render_record) != event.value:
            self.render_record.trim = event.value
        elif name in ("download", "auto-render"):
            setattr(s, name.replace("-", "_"), event.value)

    @on(Select.Changed)
    def selected(self, event):
        name, s, value = event.select.id, self.station, event.value
        if not event.control.is_mounted or not isinstance(value, str):
            return
        if name == "erase":
            s.erase = value == "Erase the originals"
        elif name == "default-playlist":
            s.change_config(playlist_id=value or None)
        elif name == "default-panels":
            s.change_config(overlay_style=PANELS[value])
        elif name == "panels" and self.render_record and s.panels_for(self.render_record) != value:
            self.render_record.panels = value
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
