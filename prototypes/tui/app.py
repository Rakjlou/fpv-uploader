"""Present the station as four fixed stages and keep job state out of the views."""

from asyncio import Lock
from functools import partial
from inspect import isawaitable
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
from textual.widgets import Button, DataTable, Footer, Input, Select, Static, TextArea

from fake import PANELS, PLAYLISTS, SCENARIOS, VISIBILITIES, Station
from model import DESCRIPTION_LIMIT, SYNC_SCENE_SECONDS, TITLE_LIMIT, Templates, duration, metadata_error
from scope import SyncReplay, SyncScope, load_trace
from widgets import (AMBER, CLIP_COLORS, GREEN, MUTED, OSD_WHITE, RED, SURFACE,
                     Checkbox, Readout, Rows, Thumbnail, checked, timeline)

STAGES = ("IMPORT", "RENDER", "PUBLISH", "SETUP")
LAMPS = {
    "absent": (MUTED, "○", "Absent"),
    "ready": (OSD_WHITE, "●", "Ready"),
    "attention": (AMBER, "●", "Attention"),
    "busy": (RED, "●", "Busy - do not unplug"),
    "safe": (GREEN, "●", "Safe to unplug"),
}
FIELDS = (Input, TextArea)
GO_GUARD_SECONDS = .6


def line(text="", id=None, classes=None):
    return Static(text, id=id, classes=classes, markup=False)


def select(id, choices, value):
    return Select([(name, name) for name in choices], value=value, allow_blank=False,
                  type_to_search=False, id=id, compact=True)


def button(text, id, **kwargs):
    return Button(text, id=id, flat=True, compact=True, **kwargs)


def secondary(text, id):
    return button(text, id, classes="secondary")


def split(left, right, id=None):
    return Horizontal(Vertical(*left, classes="left"), Vertical(*right, classes="right"),
                      id=id, classes="split")


def meter(percent, width):
    done = round(percent * width / 100)
    return Text("█" * done, AMBER).append("░" * (width - done), MUTED)


class Confirm(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "dismiss(False)", show=False)]

    def __init__(self, title, copy, accept="Close", cancel=True):
        super().__init__()
        self.heading, self.copy, self.accept, self.cancel = title, copy, accept, cancel

    def compose(self):
        with Vertical(id="confirm-dialog" if self.cancel else "help-dialog"):
            yield line(self.heading, classes="section")
            yield line(self.copy, classes="gap")
            with Horizontal(classes="dialog-buttons"):
                if self.cancel:
                    yield secondary("Cancel", "cancel")
                yield button(self.accept, "confirm")

    def on_mount(self):
        self.query_one("#confirm").focus()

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
            yield line("PREVIEW", classes="section gap")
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
        except ValueError as exc:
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


class StationCommands(Provider):
    def commands(self):
        app = self.app
        for index, name in enumerate(STAGES, 1):
            yield f"Go to {name.title()}", partial(app.action_stage, index)
            yield f"{name.title()} · GO", partial(app.stage_go, index)
        for _, label, action in app.context_actions():
            yield label, partial(app.action_context, action)
        for name in SCENARIOS:
            yield f"Scenario: {name}", partial(app.load_scenario, name)

    async def discover(self):
        for label, callback in self.commands():
            yield DiscoveryHit(label, callback)

    async def search(self, query):
        matcher = self.matcher(query)
        for label, callback in self.commands():
            if score := matcher.match(label):
                yield Hit(score, matcher.highlight(label), callback)


class StationApp(App):
    TITLE = "FPV ground station"
    CSS_PATH = "app.tcss"
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-wide")]
    COMMANDS = {StationCommands}
    BINDINGS = [
        *(Binding(str(i), f"stage({i})", show=False) for i in range(1, 10)),
        Binding("0", "stage(0)", show=False),
        Binding("g", "go", "GO"),
        Binding("l", "log", "Log"),
        Binding("question_mark", "help", "Help", key_display="?"),
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("escape", "leave", show=False, priority=True),
        *(Binding(key, f"context('{action}')", label) for key, label, action in (
            ("space", "Toggle", "toggle"), ("a", "All", "all"), ("k", "Link logs", "link"),
            ("r", "Reroll", "reroll"), ("x", "Unassign", "unassign"), ("u", "Undo", "undo"),
            ("o", "Open", "open"), ("t", "Templates", "templates"), ("v", "Replay sync", "replay"),
        )),
    ]

    def __init__(self, scenario="happy", speed=1):
        super().__init__()
        self.register_theme(Theme("osd", AMBER, warning=AMBER, error=RED, success=GREEN,
                                  accent=AMBER, foreground=OSD_WHITE, background="#121315",
                                  surface=SURFACE, panel="#24272B",
                                  variables={"text-muted": MUTED}))
        self.theme = "osd"
        self.trace = load_trace()
        self.station = Station(scenario, speed, self.trace)
        self.log_open = False
        self.draw_lock = Lock()
        self.painted = {}
        self.log_count = 0
        self.tick_timer = None
        self.stopping = False
        self.reset_view()

    def compose(self):
        yield Horizontal(*(line(id=f"device-{n}") for n in range(3)), id="devices")
        yield Horizontal(*(button(name, f"stage-{i}") for i, name in enumerate(STAGES, 1)), id="stages")
        yield VerticalScroll(id="view")
        yield Horizontal(button("g  Import", "go"), id="actions")
        yield line(id="event-last")
        yield VerticalScroll(line(id="events"), id="event-log")
        yield Footer(compact=True)

    async def on_mount(self):
        self.query_one("#event-log").display = False
        await self.redraw()
        if not self.closing:
            self.tick_timer = self.set_interval(.12, self.tick)

    @property
    def closing(self):
        return self.stopping or not self.is_running or self._exit

    def exit(self, *args, **kwargs):
        if self.tick_timer:
            self.tick_timer.stop()
        super().exit(*args, **kwargs)

    async def _shutdown(self):
        # A view can still be mounting when Pilot or the user closes the app.
        self.stopping = True
        if self.tick_timer:
            self.tick_timer.stop()
        async with self.draw_lock:
            pass
        await super()._shutdown()

    async def tick(self):
        if self.closing:
            return
        s, j = self.station, self.station.import_job
        importing = j and not j.done
        rendering = next((r for r in s.recordings if r.name == self.render_focus and not r.render_done), None)
        s.tick()
        if rendering and rendering.render_done:
            self.render_focus = ""
        if isinstance(self.screen, ModalScreen):
            return
        if self.stage == 1 and not isinstance(self.focused, FIELDS) and not isinstance(
            getattr(self.focused, "parent", None), Select
        ):
            if importing and j.done:
                if any(r.clip in j.clips for r in s.link_clips):
                    self.stage, self.linking = 2, True
                    self.go_guard = monotonic() + GO_GUARD_SECONDS
                elif j.auto_render:
                    self.handoff = next((r for r in s.recordings if r.clip in j.clips
                                         and r.status in ("Queued", "Rendering")), None)
            if self.handoff and self.handoff.status == "Rendered":
                self.stage, self.publish_focus = 3, self.handoff.name
                self.handoff = None
                self.go_guard = monotonic() + GO_GUARD_SECONDS
        await self.redraw()

    def push_screen(self, *args, **kwargs):
        self.handoff = None
        return super().push_screen(*args, **kwargs)

    def on_descendant_focus(self, event: events.DescendantFocus):
        if isinstance(event.widget, FIELDS) or isinstance(event.widget.parent, Select):
            self.handoff = None
        if isinstance(event.widget, Rows) and event.widget.id == "recordings":
            event.widget.show_cursor = True

    def reset_view(self):
        self.stage, self.linking = 1, False
        self.render_focus = self.publish_focus = ""
        self.handoff, self.go_guard = None, 0.0
        self.body_key = None

    async def load_scenario(self, name):
        self.station = Station(name, self.station.speed, self.trace)
        self.reset_view()
        if self.log_open:
            self.action_log()
        await self.redraw()

    @property
    def render_record(self):
        records = self.station.recordings
        queue = self.render_queue
        return next((r for r in records if r.name == self.render_focus),
                    next((r for r in queue if r.status == "Rendering"), queue[0] if queue else None))

    @property
    def render_queue(self):
        return [r for r in self.station.recordings if not r.render_done]

    @property
    def render_target(self):
        return next((r for r in self.publish_records if r.status == "Rendered"), None)

    def render_selectable(self, recording):
        return recording.status == "Ready" and recording not in self.station.link_clips

    @staticmethod
    def render_panel(recording):
        if not recording or not recording.render or not recording.telemetry:
            return ""
        if recording.status == "Failed":
            return "scope"
        if recording.status == "Rendering":
            return {"OPTICAL FLOW": "scope", "SYNC LOCK": "scope", "FRAMES": "frames"}.get(
                recording.render.step.name, "")
        return "report" if recording.render_done else ""

    @property
    def publish_records(self):
        records = self.station.recordings
        return [r for r in records if r.status in ("Rendered", "Publishing")] + [
            r for r in reversed(records) if r.status == "Published"
        ]

    @property
    def publish_record(self):
        records = self.publish_records
        return next((r for r in records if r.name == self.publish_focus), records[0] if records else None)

    def layout_key(self):
        s = self.station
        if self.stage == 1:
            j = s.import_job
            return (1, id(j), j.done, bool(s.card_back)) if j else (
                1, tuple(c.name for c in s.available_clips), s.drone.lamp, len(s.flash_logs))
        if self.stage == 2:
            if self.linking:
                return (2, "link", tuple(r.name for r in s.link_clips))
            r = self.render_record
            return (2, tuple((record.name, record.status) for record in s.recordings),
                    r.name if r else None, bool(r and r.logs), bool(r and r in s.link_clips),
                    bool(r and s.pending_logs), self.render_panel(r), self.size.width)
        if self.stage == 3:
            r = self.publish_record
            return (3, tuple(record.name for record in self.publish_records), r.name if r else None,
                    r.status if r else None, s.authorized)
        return (4, s.authorized, s.music_new)

    def set_text(self, id, value, *, layout=False):
        before = self.painted.get(id)
        if before != value:
            layout = layout or before is None or str(before).count("\n") != str(value).count("\n")
            self.painted[id] = value
            self.query_one("#" + id, Static).update(value, layout=layout)

    async def redraw(self):
        # Bindings and timer callbacks can enter while Textual mounts the new view.
        async with self.draw_lock:
            await self.draw()

    async def draw(self):
        if self.closing:
            return
        s = self.station
        key = self.layout_key()
        if key != self.body_key:
            self.body_key = key
            view = self.query_one("#view")
            await view.remove_children()
            if self.closing:
                return
            await view.mount(*self.build_view())
            if self.closing:
                return
            if key != self.layout_key():
                self.body_key = None
                return
            view.scroll_home(animate=False)
            table = self.query_one_optional(Rows)
            focus = table or self.query_one("#go")
            if table and self.stage in (2, 3) and not self.linking:
                names = [name for name, _ in table.cells]
                record = self.render_record if self.stage == 2 else self.publish_record
                if record and record.name in names:
                    table.move_cursor(row=names.index(record.name), scroll=False)
                elif table.id == "recordings":
                    focus = self.query_one("#go")
            focus.focus(scroll_visible=False)
            self.painted.clear()
            self.refresh_bindings()
        for i, device in enumerate((s.drone, s.card, s.youtube)):
            color, lamp, status = LAMPS[device.lamp]
            pulse = device.lamp == "busy" and self.animation_level != "none" and int(s.age * 2) % 4 == 3
            block = Text(lamp, "#A23632" if pulse else color).append(f" {device.name}", "bold")
            if device.identity:
                block.append(f"  {device.identity}")
            block.append(f"\n{status}", color)
            if device.identity and device is not s.youtube and device.lamp != "attention":
                if device is s.drone:
                    name, used, capacity, unit = "flash", s.flash, 16, "MB"
                else:
                    used = sum(c.mb for c in s.clips if not c.disk) / 1000
                    name, capacity, unit = "card", 32, "GB"
                gauge = 8 if self.size.width >= 100 else 5
                filled = min(gauge, round(gauge * used / capacity))
                block.append(f"\n{name} ", MUTED).append("▰" * filled, color)
                block.append("▱" * (gauge - filled) + f" {used:g} / {capacity} {unit}", MUTED)
            else:
                detail = "Port in use" if device is s.drone and device.lamp == "attention" else device.detail
                block.append(f"\n{detail}", MUTED)
            self.set_text(f"device-{i}", block)
        active = next((r for r in s.recordings if r.status == "Rendering"), None)
        render_count = sum(r.status in ("Ready", "Queued", "Failed") for r in s.recordings)
        uploading = next((r.publish for r in s.recordings if r.status == "Publishing"), None)
        ready = sum(r.status == "Rendered" for r in s.recordings)
        clips = len(s.plan[0])
        tabs = (f"{clips} {'clip' if clips == 1 else 'clips'}",
                f"{active.render.percent}%" if active else f"{render_count} ready",
                f"{uploading.percent}%" if uploading else f"{ready} ready", "Ready" if s.authorized else "Sign in")
        if j := s.import_job:
            if j.done:
                count = "retry" if j.failed else "done"
            else:
                lane = next((l for l in j.lanes if not l.verified and not l.failed), j.lanes[-1])
                count = f"{lane.percent}%"
            tabs = (count, *tabs[1:])
        for index, (name, count) in enumerate(zip(STAGES, tabs), 1):
            tab = self.query_one(f"#stage-{index}", Button)
            label = f"{index} {name}  {count}"
            if tab.label.plain != label:
                tab.label = label
            tab.set_class(index == self.stage, "current")
        caption, action = self.go_state()
        go = self.query_one("#go", Button)
        if go.label.plain != f"g  {caption}":
            go.label = f"g  {caption}"
        go.disabled = action is None
        self.set_text("event-last", s.events[-1])
        if self.log_open and self.log_count != len(s.events):
            self.paint_events()
        self.paint_view()

    def build_view(self):
        return (self.import_view, self.render_view, self.publish_view, self.setup_view)[self.stage - 1]()

    def import_view(self):
        s, j = self.station, self.station.import_job
        if j:
            yield Readout(id="readout")
            if j.done:
                count = sum(c.imported for c in j.clips)
                files = f"{count} {'clip' if count == 1 else 'clips'}"
                yield line(f"{files} imported · {len(j.logs)} logs saved"
                           + (" · Originals erased" if j.erase else " · Originals kept"))
                yield line(id="auto-progress", classes="muted")
            yield line(id="lanes")
            if j.done:
                actions = [secondary("Import another flight", "new-import")]
                if not j.erase and s.erase_targets():
                    actions.append(secondary("Erase originals now", "erase-now"))
                yield Horizontal(*actions, classes="chips")
            return
        rows = [(c.name, self.clip_cells(c)) for c in s.available_clips]
        left = [line("CARD CLIPS", classes="section")]
        left += [Rows(("", "Clip", "Time", "Size", "Status"), rows, id="clips")] if rows else [
            line("Insert the DVR card to find clips." if s.card.lamp == "absent" else "No clips on the card."),
        ]
        left.append(button("Add files from disk", "add-disk", classes="gap"))
        if s.card.lamp == "absent" or s.drone.lamp in ("absent", "attention"):
            left.append(line(id="watch", classes="muted gap"))
        right = [line("FLIGHT DATA", classes="section")]
        if s.drone.lamp == "attention":
            right.append(line(s.drone.detail))
        elif s.drone.lamp in ("ready", "safe") and s.flash:
            right.append(Checkbox(f"Download blackbox ({s.flash:g} MB, about {duration(s.flash / .09)})",
                                  s.download, id="download", compact=True))
        else:
            right.append(line("Plug in the drone by USB." if s.drone.lamp == "absent" else
                              "No blackbox data available."))
        right.extend([
            line("WHEN VERIFIED", classes="section gap"),
            select("erase", ("Erase card clips and drone flash", "Keep originals"),
                   "Erase card clips and drone flash" if s.erase else "Keep originals"),
            Checkbox("Render as soon as imported", s.auto_render, id="auto-render", compact=True, classes="gap"),
            line("Only imported clips are deleted from the card. The entire drone flash is erased "
                 "only after its complete dump is saved.", classes="muted gap"),
        ])
        yield split(left, right, id="import-layout")

    @staticmethod
    def clip_cells(clip):
        return checked(clip.selected), clip.name, f"{duration(clip.seconds):>5}", f"{clip.mb:>4} MB", (
            "IMPORTED" if clip.imported else "NEW")

    def render_rows(self, headings):
        rows = []
        done = [r for r in self.station.recordings if r.render_done]
        for r in [*self.render_queue, *done]:
            if done and r is done[0]:
                rows.append(("done", tuple(Text("DONE", "bold") if name == "Recording" else "" for name in headings)))
            status = r.status
            if status == "Rendering":
                status = f"Rendering {r.render.percent}%"
            elif status == "Published":
                status = f"Published #{r.number}"
            elif status == "Publishing":
                status = "Rendered"
            badge = Text("LINK LOGS", AMBER) if r in self.station.link_clips else (
                "Blackbox" if r.logs else "—")
            values = {"": checked(r.selected) if self.render_selectable(r) else "", "Recording": r.name,
                      "Time": duration(r.clip.seconds), "Telemetry": badge if not r.render_done else "",
                      "Status": status}
            rows.append((r.name, tuple(values[name] for name in headings)))
        return rows

    def render_table(self, side_by_side):
        """Reserve the full status label and shed optional columns when space runs out."""

        width = self.size.width - (2 if self.size.width < 100 else 4)
        if side_by_side:
            width = (width - 2) * 5 // 11
        status_width = max([14, *(len(f"Published #{r.number}") for r in self.station.recordings
                                   if r.status == "Published")])
        columns = {"": 1, "Recording": 12, "Time": 5, "Telemetry": 9, "Status": status_width}
        for optional in ("Time", "Telemetry"):
            if sum(columns.values()) + 2 * len(columns) + 1 > width:
                del columns[optional]
        return Rows(tuple(columns), self.render_rows(columns), widths=tuple(columns.values()),
                    show_cursor=self.render_record is not None, id="recordings")

    def render_view(self):
        s, r = self.station, self.render_record
        if self.linking:
            yield self.link_view()
            return
        mode = self.render_panel(r)
        active = r and r.status in ("Rendering", "Failed")
        side_by_side = bool(active or (r and r.render_done) or self.size.width >= 100)
        left = []
        right = []
        if s.recordings:
            if self.render_queue:
                left.append(line("RENDER QUEUE", classes="section"))
            left.append(self.render_table(side_by_side))
        if not self.render_queue:
            target = self.render_target
            empty = (line("Nothing to render."), line(
                f"{target.name} is ready to publish." if target else "Import a flight to start.",
                classes="muted"))
            if r and r.render_done:
                left[:0] = empty
            else:
                right.extend(empty)
        if r and r.render_done:
            right.append(line("RENDER REPORT", classes="section"))
            if r.render:
                right.append(line(id="pipeline"))
                if r.telemetry and self.trace is not None:
                    right.append(button("v  Replay sync", "replay", classes="secondary"))
            else:
                right.append(line("Render complete.", classes="muted"))
        elif active:
            if r.status == "Failed":
                right.append(Horizontal(button("Link logs", "link"),
                                        button("Render without telemetry", "plain"), classes="render-recovery"))
            right.append(line(id="pipeline"))
        elif r:
            if r.logs:
                right += [line("TELEMETRY PANELS", classes="section"),
                          select("panels", PANELS, r.panels),
                          Checkbox("Trim idle phases", r.trim, id="trim", compact=True)]
            if r in s.link_clips or s.pending_logs:
                right.append(button("Link logs", "link", classes="gap"))
            right += [line("SOUNDTRACK · RANDOM", classes="section gap"), line(id="tracks"),
                      button("Reroll soundtrack", "reroll")]
        if r and r.render and r.telemetry and self.trace is None and (active or r.render_done):
            right.append(line("Run capture_sync.py to see the sync scope", classes="muted"))
        body = [split(left, right, id="render-layout")] if left else right
        if mode == "scope" and self.trace is not None:
            body.append(SyncScope(self.trace, replay=not s.trace_matches(r.clip), id="sync-scope"))
        if mode == "frames":
            body.append(Thumbnail(id="frame-image"))
        if mode in ("frames", "report"):
            body.append(line(id="timeline"))
        yield Vertical(*body, id="render-body", classes=None if side_by_side else "render-idle")

    def link_rows(self):
        s = self.station
        names = [r.name for r in s.link_clips]
        rows = []
        boot = None
        for log in s.link_logs:
            if log.boot != boot:
                boot = log.boot
                rows.append((f"boot-{boot}", (Text(f"BOOT {boot}", "bold"), "", "", "")))
            tag = Text("Unassigned", MUTED)
            if log.clip in names:
                i = names.index(log.clip)
                tag = Text(f"{i + 1}  {log.clip}", CLIP_COLORS[i % len(CLIP_COLORS)])
            elif log.clip:
                tag = Text(log.clip)
            rows.append((str(log.number), (f"{log.number:>3}", f"{duration(log.seconds):>5}", log.throttle, tag)))
        return rows

    def link_view(self):
        s = self.station
        left = [line("LINK LOGS", classes="section")]
        for i, r in enumerate(s.link_clips):
            left.append(line(Text(f"{i + 1}  {r.name}", CLIP_COLORS[i % len(CLIP_COLORS)])))
        left += [line(id="suggested", classes="gap"),
                 line("Click or Space cycles. Digits assign the highlighted log or boot. "
                      "0 unassigns. Unassigned logs are kept. Clips can stay without logs.", classes="muted gap"),
                 button("Back to render queue", "close-link", classes="gap")]
        right = [Rows(("Log", "Time", "Throttle", "Clip"), self.link_rows(), id="logs")]
        return split(left, right, id="link-layout")

    def publish_cells(self, r):
        if r.status == "Published":
            return f"#{r.number}", r.link
        return r.name, "Resume" if r.publish and r.status == "Rendered" else r.status

    def publish_view(self):
        s, r = self.station, self.publish_record
        if not r:
            yield line("No rendered videos ready to publish.")
            return
        rows = []
        for record in self.publish_records:
            if record.status == "Published" and not any(k == "history" for k, _ in rows):
                rows.append(("history", (Text("PUBLISHED", "bold"), "")))
            rows.append((record.name, self.publish_cells(record)))
        left = [line("READY TO PUBLISH", classes="section"), Rows(("Recording", "Status / Link"), rows, id="publish-list")]
        if r.status == "Published":
            right = [Readout("LIVE", GREEN), line(s.text(r, True)), line(r.link, classes="gap"),
                     Horizontal(secondary("Copy link", "copy"), button("Open", "open"), classes="chips")]
        elif r.status == "Publishing":
            right = [line(s.text(r, True), classes="section"), line(id="pipeline"),
                     button("Interrupt publish", "pause-publish", classes="gap")]
        else:
            right = []
            if not s.authorized:
                right.append(button("Sign in to YouTube", "authorize"))
            if r.publish:
                right += [line(s.text(r, True)),
                          line(f"Publish interrupted. {r.publish.step.name} pending.", classes="gap")]
                yield split(left, right, id="publish-layout")
                return
            left.append(Thumbnail(id="preview-image"))
            right += [
                line(id="title-label"), Input(s.text(r, True), id="title", compact=True, select_on_focus=False),
                button("Reset to template", "reset-title"),
                line("VISIBILITY", classes="section"), select("visibility", VISIBILITIES, r.visibility),
                line("PLAYLIST", classes="section"), select("playlist", PLAYLISTS, r.playlist),
                line(id="description-label"), TextArea(s.text(r, False), id="description", compact=True),
                button("Reset to template", "reset-description"),
                button("Templates", "templates"),
            ]
        yield split(left, right, id="publish-layout")

    def setup_view(self):
        s = self.station
        yield split([
            line("YOUTUBE ACCOUNT", classes="section"),
            line(f"Air75 Pilot · expires in {s.auth_days} days" if s.authorized else "Sign-in expired"),
            button("Authorize YouTube", "authorize"),
            line("PLAYLIST", classes="section gap"), select("default-playlist", PLAYLISTS, s.playlist),
            line("MUSIC LIBRARY", classes="section gap"),
            line("24 tracks · 3 new files" if s.music_new else "27 tracks"),
            button("Add new tracks", "add-music", disabled=not s.music_new),
        ], [
            line("DEFAULTS", classes="section"), select("default-panels", PANELS, s.panels),
            Checkbox("Trim idle phases", s.trim, id="default-trim", compact=True),
            line("Visibility", classes="muted"), select("default-visibility", VISIBILITIES, s.visibility),
            Checkbox("Erase originals after verification", s.default_erase, id="default-erase", compact=True),
            line("FOLDERS", classes="section gap"),
            *(widget for i, (name, value) in enumerate(s.folders.items()) for widget in
              (line(name, classes="muted"), Input(value, id=f"folder-{i}", compact=True))),
        ])

    def paint_rows(self, id, rows):
        table = self.query_one("#" + id, Rows)
        for row, cells in enumerate(rows):
            for col, (before, value) in enumerate(zip(table.get_row_at(row), cells)):
                if before != value:
                    table.update_cell_at(Coordinate(row, col), value, update_width=table.widths[col] is None)

    def paint_view(self):
        s = self.station
        if self.stage == 1:
            j = s.import_job
            if not j:
                if self.query_one_optional("#clips"):
                    self.paint_rows("clips", [self.clip_cells(clip) for clip in s.available_clips])
                if self.query_one_optional("#watch"):
                    tick = ("·", "··", "···")[int(s.age * 2) % 3] if self.animation_level != "none" else "·"
                    self.set_text("watch", f"Watching USB and card reader {tick}")
                return
            percent = min((lane.percent for lane in j.lanes if not lane.failed), default=0)
            readout = ("SAFE TO UNPLUG", GREEN) if j.done and not j.failed else (
                ("", "") if j.done else (f"{percent}%", AMBER))
            self.query_one("#readout", Readout).show(*readout)
            if progress := self.query_one_optional("#auto-progress", Static):
                active = next((r for r in s.recordings if r.clip in j.clips
                               and r.status in ("Rendering", "Queued")), None)
                progress.display = active is not None
                if active:
                    status = f"{active.render.percent}%" if active.status == "Rendering" else "Queued"
                    self.set_text("auto-progress", f"RENDER  {active.name}  {status}")
            lanes = self.query_one("#lanes")
            width = lanes.size.width or self.query_one("#view").content_region.width
            parts = []
            for lane in j.lanes:
                color = RED if lane.failed or lane.phase == "Erase" else (
                    GREEN if lane.verified else "")
                part = Text(lane.name, "bold").append(f"  {lane.phase}\n", color)
                bar = meter(lane.percent, width)
                part.append_text(bar).append("\n").append_text(bar)
                if not lane.failed:
                    part.append(f"\n{lane.percent:>3}%  {lane.amount:.1f} / {lane.total:g} MB")
                    finished = lane.verified and lane.phase != "Erase"
                    rate = lane.total / lane.elapsed if finished else lane.rate
                    speed = f"{rate * 1000:.0f} KB/s" if rate < 1 else f"{rate:.1f} MB/s"
                    if finished:
                        part.append(f"  AVG {speed}  Total {duration(lane.elapsed)}", MUTED)
                    else:
                        remaining = max(lane.hold, (lane.total - lane.amount) / lane.rate)
                        part.append(f"  {speed}  ETA {duration(remaining + .99)}", MUTED)
                parts.append(part)
            self.set_text("lanes", Text("\n\n", no_wrap=True).join(parts))
        elif self.stage == 2:
            if self.linking:
                self.paint_rows("logs", [cells for _, cells in self.link_rows()])
                self.set_text("suggested", Text("Suggested assignments", AMBER) if s.suggested else
                              "Review assignments")
                return
            r = self.render_record
            if table := self.query_one_optional("#recordings", Rows):
                self.paint_rows("recordings", [cells for _, cells in self.render_rows(table.headings)])
            if r:
                if self.query_one_optional("#tracks"):
                    self.set_text("tracks", "\n".join(r.tracks), layout=True)
                if self.query_one_optional("#pipeline"):
                    self.set_text("pipeline", self.pipeline(r.render, compact=self.size.width < 100))
                if scope := self.query_one_optional(SyncScope):
                    self.paint_scope(scope, r)
                if ruler := self.query_one_optional("#timeline"):
                    progress = None
                    if self.render_panel(r) == "frames":
                        progress = 100 * r.render.elapsed / r.render.step.seconds
                    width = ruler.size.width or self.query_one("#view").content_region.width
                    if width:
                        self.set_text("timeline", timeline(progress, r, width))
        elif self.stage == 3:
            r = self.publish_record
            if self.query_one_optional("#pipeline"):
                self.set_text("pipeline", self.pipeline(r.publish, mb=r.clip.mb))
            if self.query_one_optional("#title-label"):
                title, desc = s.text(r, True), s.text(r, False)
                for name, length, limit, edited, unit, error in (
                    ("title", len(title), TITLE_LIMIT, r.title is not None, "", metadata_error(title, "")),
                    ("description", len(desc.encode()), DESCRIPTION_LIMIT, r.description is not None, " bytes",
                     metadata_error(None, desc)),
                ):
                    label = Text(f"{name.upper()}  {length} / {limit}{unit}", RED if error else MUTED)
                    if edited:
                        label.append("  edited", AMBER)
                    self.set_text(name + "-label", label)
                    self.query_one("#reset-" + name).display = edited

    def paint_scope(self, scope, recording):
        job = recording.render
        fraction = min(1.0, job.elapsed / job.step.seconds)
        if job.step.name == "OPTICAL FLOW":
            scope.state(0, fraction, simulated=job.simulated)
        elif job.simulated:
            scope.state(1, fraction, simulated=job.simulated)
        else:
            remaining = fraction * sum(SYNC_SCENE_SECONDS[1:])
            for scene, seconds in enumerate(SYNC_SCENE_SECONDS[1:], 1):
                if remaining <= seconds or scene == 3:
                    scope.state(scene, remaining / seconds)
                    break
                remaining -= seconds

    @staticmethod
    def pipeline(job, mb=0, compact=False):
        lines = []
        for i, step in enumerate(job.steps):
            if i < job.index:
                result = step.result
                if compact and step.name == "SYNC LOCK":
                    result = result.replace("  drift ", "\ndrift ")
                result = result.replace("\n", "\n" + " " * 16)
                row = Text("✓ ", GREEN).append(f"{step.name:<13} {result}")
            elif i == job.index and job.error:
                row = Text(f"× {step.name:<13} {job.error}", RED)
            elif i == job.index:
                pct = int(100 * job.elapsed / step.seconds)
                row = Text("› ", AMBER).append(f"{step.name:<13} {pct:>3}%")
                if step.name in ("FRAMES", "UPLOAD"):
                    rate = f"{mb / step.seconds:.1f} MB/s" if mb else step.result
                    row.append(f"  {rate}  ETA {duration(step.seconds - job.elapsed + .99)}")
            else:
                row = Text(f"· {step.name}", MUTED)
            lines.append(row)
        return Text("\n", no_wrap=True, overflow="ellipsis").join(lines)

    def go_state(self):
        s = self.station
        if self.stage == 1:
            j = s.import_job
            if j:
                if j.failed:
                    return "RETRY CARD IMPORT", None if s.card_back else s.retry_card
                if not j.done:
                    return "IMPORT IN PROGRESS", None
                return "GO TO RENDER", partial(self.show_imported, j)
            clips, logs = s.plan
            names = [f"{len(clips)} CLIP{'S' if len(clips) != 1 else ''}"] if clips else []
            if logs:
                names.append("BLACKBOX" if clips else "BLACKBOX ONLY")
            armed = bool(s.erase and (logs or any(not clip.disk for clip in clips)))
            caption = "IMPORT " + (" + ".join(names) or "FLIGHT")
            if clips and s.drone.lamp == "attention":
                caption += ", NO BLACKBOX"
            return caption + (", THEN ERASE" if armed else ""), s.start_import if names else None
        if self.stage == 2:
            r = self.render_record
            if self.linking:
                return f"LINK {len(s.link_clips)} CLIPS", self.accept_links
            selected = [rec for rec in self.render_queue if rec.selected and self.render_selectable(rec)]
            if s.link_clips and (r in s.link_clips or not selected):
                return "LINK LOGS", self.open_links
            count = len(selected)
            if count:
                return f"RENDER {count} {'RECORDING' if count == 1 else 'RECORDINGS'}", partial(s.start_render, selected)
            if r and r.status == "Failed":
                return "CHANGE LINKED LOGS", self.open_links
            if any(x.status in ("Rendering", "Queued") for x in s.recordings):
                return "RENDERING", None
            if self.render_queue:
                return "RENDER RECORDINGS", None
            target = self.render_target
            return ("GO TO PUBLISH" if target else "GO TO IMPORT"), partial(self.leave_render, target)
        if self.stage == 3:
            r = self.publish_record
            if not r:
                return "PUBLISH VIDEO", None
            if r.status == "Published":
                return "OPEN VIDEO", self.open_video
            if r.status == "Publishing":
                return "PUBLISHING", None
            if not s.authorized:
                return "SIGN IN TO YOUTUBE", s.authorize
            if any(other.publish and other.publish.step for other in s.recordings if other is not r):
                return "ANOTHER PUBLISH IS PENDING", None
            if r.publish:
                return "RESUME PUBLISH", partial(s.start_publish, r)
            error = metadata_error(s.text(r, True), s.text(r, False))
            return f"PUBLISH 1 VIDEO - {r.visibility.upper()}", None if error else partial(self.publish_video, r)
        if not s.authorized:
            return "AUTHORIZE YOUTUBE", s.authorize
        if s.music_new:
            return "ADD 3 MUSIC FILES", s.add_music
        return "GO TO IMPORT", partial(self.show_stage, 1)

    def context_actions(self):
        s, r = self.station, self.render_record
        if self.stage == 1 and not s.import_job and s.available_clips:
            yield "space", "Toggle", "toggle"
            yield "a", "Select all", "all"
        if self.stage == 2 and self.linking:
            yield "space", "Cycle assignment", "toggle"
            yield "x", "Unassign", "unassign"
            yield "u", "Undo", "undo"
        if self.stage == 2 and r and not self.linking:
            if self.render_selectable(r):
                yield "space", "Toggle", "toggle"
            if not r.render_done and (r in s.link_clips or s.pending_logs or r.status == "Failed"):
                yield "k", "Link logs", "link"
            if r.status == "Ready":
                yield "r", "Reroll", "reroll"
            if r.render_done and r.render and r.telemetry and self.trace is not None:
                yield "v", "Replay sync", "replay"
        if self.stage == 3:
            yield "t", "Templates", "templates"
            if self.publish_record and self.publish_record.link:
                yield "o", "Open", "open"

    def check_action(self, action, parameters):
        if isinstance(self.screen, ModalScreen):
            return action == "quit"
        if isinstance(self.focused, FIELDS) and action in ("stage", "go", "log", "help", "context"):
            return False
        if action == "leave":
            return isinstance(self.focused, FIELDS) or (self.linking and not isinstance(getattr(self.focused, "parent", None), Select))
        if action == "stage":
            return self.linking or 1 <= parameters[0] <= 4
        if action == "context":
            return any(parameters[0] == name for _, _, name in self.context_actions())
        return True

    async def action_stage(self, index):
        if self.linking:
            await self.assign_logs(index)
        else:
            await self.show_stage(index)

    async def show_stage(self, index):
        if index != self.stage:
            self.handoff = None
            if index == 2 and self.render_record and self.render_record.render_done:
                self.render_focus = ""
        self.stage, self.linking = index, False
        await self.redraw()

    async def stage_go(self, index):
        await self.show_stage(index)
        await self.go()

    async def action_go(self):
        if monotonic() >= self.go_guard:
            await self.go()

    async def go(self):
        _, action = self.go_state()
        if action is None:
            return
        if self.stage == 3:
            self.publish_focus = self.publish_record.name
        result = action()
        if isawaitable(result):
            await result
        elif not isinstance(self.screen, ModalScreen):
            await self.redraw()

    async def show_imported(self, job):
        current = next((r for r in self.station.recordings if any(r.clip is c for c in job.clips)), None)
        if current and not current.render_done:
            self.render_focus = current.name
        await self.show_stage(2)

    async def accept_links(self):
        self.station.accept_links()
        await self.show_stage(2)

    async def leave_render(self, target):
        if target:
            self.publish_focus = target.name
            await self.show_stage(3)
        else:
            s = self.station
            if (j := s.import_job) and j.done and not j.failed:
                s.reset_import()
            await self.show_stage(1)

    def publish_video(self, recording):
        s = self.station
        if recording.visibility == "Public":
            self.push_screen(Confirm("PUBLISH TO YOUTUBE",
                                     f"{s.text(recording, True)}\n\nThis video is Public. Subscribers are notified.",
                                     "Publish"), partial(self.confirm_publish, recording))
        else:
            s.start_publish(recording)

    async def confirm_publish(self, recording, accepted):
        if accepted:
            self.station.start_publish(recording)
            await self.redraw()

    async def action_context(self, action):
        s = self.station
        if action == "toggle":
            if self.linking:
                await self.assign_logs()
            else:
                table = self.query_one_optional(Rows)
                if table and table.row_count:
                    await self.activate_row(table, table.cells[table.cursor_row][0])
        elif action == "all":
            selected = not all(c.selected for c in s.available_clips)
            for clip in s.available_clips:
                clip.selected = selected
        elif action == "link":
            await self.open_links()
        elif action == "reroll":
            s.reroll(self.render_record)
        elif action == "unassign":
            await self.assign_logs(0)
        elif action == "undo":
            s.undo_links()
        elif action == "open":
            self.open_video()
        elif action == "templates":
            self.push_screen(TemplateDialog(s, self.publish_record or s.preview()), self.save_templates)
            return
        elif action == "replay":
            self.push_screen(SyncReplay(self.trace, replay=not s.trace_matches(self.render_record.clip)))
            return
        await self.redraw()

    async def save_templates(self, draft):
        if draft:
            self.station.templates = draft
            self.body_key = None
            await self.redraw()

    async def open_links(self):
        if not self.station.link_clips and self.render_record:
            self.station.edit_links(self.render_record)
        if self.station.link_clips:
            self.linking = True
            await self.redraw()

    async def assign_logs(self, digit=None):
        table = self.query_one_optional("#logs", Rows)
        if table and table.row_count:
            key = table.cells[table.cursor_row][0]
            logs = [log for log in self.station.link_logs if str(log.number) == key or f"boot-{log.boot}" == key]
            if logs:
                self.station.assign(logs, digit)
                await self.redraw()

    def open_video(self):
        r = self.publish_record
        if r and r.link:
            self.notify(f"Open {r.link}", markup=False)

    def action_log(self):
        self.log_open = not self.log_open
        self.query_one("#event-last").display = not self.log_open
        self.query_one("#event-log").display = self.log_open
        if self.log_open:
            self.paint_events()

    def paint_events(self):
        self.set_text("events", "\n".join(self.station.events), layout=True)
        self.call_after_refresh(self.query_one("#event-log").scroll_end, animate=False)
        self.log_count = len(self.station.events)

    def action_help(self):
        self.push_screen(Confirm("GROUND STATION KEYS",
                                 "1–4  Switch stages\nG  GO for this stage\nL  Open or close the event log\n"
                                 "Tab / Shift+Tab  Move focus\nArrows  Move through rows or choices\n"
                                 "Space  Toggle a row\nEsc  Leave a text field or close Link logs\n"
                                 "Ctrl+P  Commands and scenarios\nCtrl+Q  Quit",
                                 cancel=False))

    def action_quit(self):
        if self.station.running and not isinstance(self.screen, ModalScreen):
            self.push_screen(Confirm("QUIT GROUND STATION",
                                     "Jobs are still running. Quit and stop the jobs?", "Quit"),
                             lambda accepted: self.exit() if accepted else None)
        elif not self.station.running:
            self.exit()

    async def action_leave(self):
        if isinstance(self.screen, ModalScreen):
            return
        if isinstance(self.focused, FIELDS):
            (self.query_one_optional(Rows) or self.query_one("#go")).focus(scroll_visible=False)
        elif self.linking:
            self.linking = False
            await self.redraw()

    @on(DataTable.RowHighlighted)
    async def row_highlighted(self, event):
        table = event.data_table
        if (table is self.query_one_optional(Rows) and table.clicked_column is None
                and table.cursor_row == event.cursor_row and event.row_key.value not in ("history", "done")):
            if table.id == "recordings" and event.row_key.value != getattr(self.render_record, "name", None):
                self.render_focus = event.row_key.value
                await self.redraw()
            elif table.id == "publish-list" and event.row_key.value != self.publish_record.name:
                self.publish_focus = event.row_key.value
                await self.redraw()

    @on(DataTable.RowSelected)
    async def row_selected(self, event):
        if event.data_table is self.query_one_optional(Rows):
            await self.activate_row(event.data_table, event.row_key.value)

    async def activate_row(self, table, key):
        s = self.station
        column, table.clicked_column = table.clicked_column, None
        if table.id == "clips":
            next(c for c in s.clips if c.name == key).toggle()
        elif table.id == "logs":
            await self.assign_logs()
        elif table.id == "recordings" and key != "done":
            self.render_focus = key
            r = self.render_record
            if column is not None and table.headings[column] == "Telemetry" and r in s.link_clips:
                await self.open_links()
            elif self.render_selectable(r):
                r.selected = not r.selected
        elif table.id == "publish-list" and key != "history":
            self.publish_focus = key
        await self.redraw()

    @on(Button.Pressed)
    async def pressed(self, event):
        name, s = event.button.id, self.station
        if name.startswith("stage-"):
            await self.show_stage(int(name[-1]))
        elif name == "go":
            await self.go()
        elif name in ("templates", "link", "open", "reroll", "replay"):
            await self.action_context(name)
        elif name == "add-disk":
            s.add_disk()
        elif name == "authorize":
            s.authorize()
        elif name == "add-music":
            s.add_music()
        elif name == "new-import":
            s.reset_import()
            self.handoff = None
        elif name == "erase-now":
            targets = "\n".join(s.erase_targets())
            self.push_screen(Confirm("ERASE ORIGINALS", targets, "Erase originals"),
                             lambda yes: s.erase_originals() if yes else None)
        elif name == "close-link":
            self.linking = False
        elif name == "plain":
            s.render_plain(self.render_record)
        elif name in ("reset-title", "reset-description"):
            field = name.removeprefix("reset-")
            setattr(self.publish_record, field, None)
            self.body_key = None
        elif name == "pause-publish":
            s.pause_publish(self.publish_record)
        elif name == "copy":
            self.copy_to_clipboard(self.publish_record.link)
            self.notify("Link copied.")
        if not isinstance(self.screen, ModalScreen):
            await self.redraw()

    @on(Checkbox.Changed)
    def checkbox(self, event):
        if not event.control.is_mounted:
            return
        target, field = {
            "download": (self.station, "download"), "auto-render": (self.station, "auto_render"),
            "trim": (self.render_record, "trim"), "default-trim": (self.station, "trim"),
            "default-erase": (self.station, "default_erase"),
        }[event.checkbox.id]
        setattr(target, field, event.value)
        if field == "default_erase":
            self.station.erase = event.value

    @on(Select.Changed)
    def selected(self, event):
        name, s = event.select.id, self.station
        if event.control.is_mounted and isinstance(event.value, str):
            if name == "erase":
                s.erase = event.value.startswith("Erase")
            else:
                target = s if name.startswith("default-") else (
                    self.render_record if name == "panels" else self.publish_record)
                setattr(target, name.removeprefix("default-"), event.value)

    @on(Input.Changed)
    @on(TextArea.Changed)
    def edited(self, event):
        widget = event.control
        if isinstance(self.screen, ModalScreen) or not widget.is_mounted:
            return
        if widget.id.startswith("folder-"):
            key = list(self.station.folders)[int(widget.id[-1])]
            self.station.folders[key] = widget.value
        elif widget.id in ("title", "description"):
            r = self.publish_record
            value = widget.value if isinstance(widget, Input) else widget.text
            if value != self.station.text(r, widget.id == "title"):
                setattr(r, widget.id, value)
