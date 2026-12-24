"""Offer a terminal menu for the existing CLI.

The home screen reads local status without opening the drone's serial port or
loading YouTube credentials. Each task gives the CLI its own process and
displays its piped output, so the CLI owns progress and all changes to data.
"""

import asyncio
import codecs
import os
import sys
from collections.abc import Callable
from io import IncrementalNewlineDecoder
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Log, Static

from . import importer, msp, sources
from .config import Config, load_config
from .errors import FpvError

MENUS = {
    "import": ("Import", ("import-keep", "import-erase")),
    "publish": ("Publish", ("render", "unlisted", "public")),
    "tools": ("Tools", ("sync", "auth", "playlists")),
}
TASKS = {
    "import-keep": ("Import, keep originals", ("import", "--keep")),
    "import-erase": ("Import and erase", ("import",)),
    "render": ("Render only (no upload)", ("render",)),
    "unlisted": ("Publish unlisted", ("run", "--unlisted")),
    "public": ("Publish public", ("run",)),
    "sync": ("Sync tracks", ("tracks", "sync")),
    "auth": ("YouTube authorization", ("auth",)),
    "playlists": ("List playlists", ("playlists",)),
}
ERASE_WARNING = (
    "The imported videos will be deleted from the SD card and the drone's blackbox flash erased "
    "only after all copies are verified."
)
IMPORT_DONE = "Import done. Check the log for SD card removal and linking instructions."
OUTPUT_CHUNK_BYTES = 64 * 1024


def cli_args(action: str, config_path: Path) -> list[str]:
    return [sys.executable, "-u", "-m", "fpv_uploader.cli", *TASKS[action][1], "--config", str(config_path)]


def _status(check: Callable[[], str | int]) -> str:
    try:
        return str(check())
    except (FpvError, OSError) as exc:
        return str(exc)


def _drone_status() -> str:
    # Import can still succeed because find_flight_controller also tries other USB serial ports.
    return "detected" if msp.stm32_ports() else "not detected"


def _card_status(cfg: Config) -> str:
    root, videos = importer.find_dvr_videos(cfg)
    return f"{root} ({len(videos)} videos)"


def _video_count(cfg: Config) -> int:
    return len(sources.discover(cfg)[0])


def _youtube_status(cfg: Config) -> str:
    return "authorized" if cfg.token_file.exists() else "not authorized (a browser will open)"


class HomeScreen(Screen):
    BINDINGS = [Binding("r,R", "refresh_status", "Refresh")]

    def __init__(self, config_path: Path) -> None:
        super().__init__()
        self.config_path = config_path

    def compose(self) -> ComposeResult:
        yield Static("FPV Uploader", classes="title")
        yield Static(id="home-status", markup=False)
        with Horizontal(classes="actions"):
            for name, (label, _) in MENUS.items():
                yield Button(label, id=name, action=f"app.open_menu({name!r})")
            yield Button("Refresh", id="refresh", action="screen.refresh_status")
            yield Button("Quit", id="quit", action="app.quit")
        yield Static("R to refresh · Ctrl+Q to quit", classes="hint")

    def on_screen_resume(self) -> None:
        self.action_refresh_status()

    def action_refresh_status(self) -> None:
        try:
            cfg = load_config(self.config_path)
        except (FpvError, OSError) as exc:
            cfg = None
            lines = [f"Config: {exc}"]
        else:
            lines = [
                f"Config: {self.config_path}",
                f"Drone: {_status(_drone_status)}",
                f"SD card: {_status(lambda: _card_status(cfg))}",
                f"Videos to publish: {_status(lambda: _video_count(cfg))}",
                f"YouTube: {_status(lambda: _youtube_status(cfg))}",
            ]
        self.query_one("#home-status", Static).update("\n".join(lines))
        for name in MENUS:
            self.query_one(f"#{name}", Button).disabled = cfg is None


class MenuScreen(Screen):
    BINDINGS = [Binding("escape", "app.pop_screen", "Back")]

    def __init__(self, menu: str) -> None:
        super().__init__()
        self.title_text, self.choices = MENUS[menu]

    def compose(self) -> ComposeResult:
        yield Static(self.title_text, classes="title")
        for choice in self.choices:
            yield Button(TASKS[choice][0], id=choice, action=f"app.choose({choice!r})")
        yield Button("Back", id="back", action="app.pop_screen")


class ConfirmScreen(ModalScreen[bool]):
    AUTO_FOCUS = "#cancel"
    BINDINGS = [Binding("escape", "screen.dismiss(False)", "Cancel")]

    def __init__(self, prompt: str, confirm_label: str) -> None:
        super().__init__()
        self.prompt = prompt
        self.confirm_label = confirm_label

    def compose(self) -> ComposeResult:
        with Vertical(id="confirmation"):
            yield Static(self.prompt, markup=False)
            with Horizontal(classes="actions"):
                yield Button(self.confirm_label, variant="error", id="confirm", action="screen.dismiss(True)")
                yield Button("Cancel", id="cancel", action="screen.dismiss(False)")


class TaskScreen(Screen):
    BINDINGS = [Binding("escape", "back", "Back or stop")]

    def __init__(self, action: str, command: list[str]) -> None:
        super().__init__()
        self.title_text, args = TASKS[action]
        self.is_import = args[0] == "import"
        self.command = command
        self.process: asyncio.subprocess.Process | None = None
        self.running = True
        self.stop_requested = False
        self.quit_after_stop = False

    def compose(self) -> ComposeResult:
        yield Static(self.title_text, classes="title")
        yield Log(id="task-log")
        yield Static("Running…", id="task-status")
        if self.is_import:
            yield Static(IMPORT_DONE, id="import-done")
        with Horizontal(classes="actions"):
            if self.is_import:
                yield Button("Publish now", id="publish-now", action="app.open_menu('publish')")
            else:
                yield Button("Stop", id="stop", action="screen.back")
            yield Button("Back", id="back", action="screen.back", disabled=True)

    def on_mount(self) -> None:
        self.run_worker(self._run_command())

    async def _run_command(self) -> None:
        log = self.query_one(Log)
        try:
            self.process = await asyncio.create_subprocess_exec(
                *self.command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.DEVNULL,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
        except OSError as exc:
            log.write_line(str(exc))
            self._finish("Failed to start")
            return

        # A stop can be confirmed while the subprocess is still starting.
        if self.stop_requested:
            self._terminate()
        output = self.process.stdout
        assert output is not None

        def write_output(text: str) -> None:
            if text:
                # Keep the scroll position while the user is reading earlier output.
                follow = log.is_vertical_scroll_end and not log.is_vertical_scrollbar_grabbed
                log.write(text, scroll_end=follow)

        # Keep CRLF pairs together when they are split across reads.
        decoder = IncrementalNewlineDecoder(
            codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=False
        )
        # A custom description can contain a line longer than StreamReader.readline allows.
        while chunk := await output.read(OUTPUT_CHUNK_BYTES):
            write_output(decoder.decode(chunk))
        write_output(decoder.decode(b"", final=True))
        code = await self.process.wait()
        if self.stop_requested:
            separator = "\n" if log.lines and log.lines[-1] else ""
            write_output(f"{separator}You can resume the run safely.")
        self._finish("Done" if code == 0 else f"Failed (exit code {code})", success=code == 0)

    def _finish(self, status: str, *, success: bool = False) -> None:
        self.running = False
        self.query_one("#task-status", Static).update(status)
        if self.is_import:
            if success:
                self.query_one("#import-done", Static).display = True
                self.query_one("#publish-now", Button).display = True
        else:
            self.query_one("#stop", Button).display = False
        back = self.query_one("#back", Button)
        back.disabled = False
        back.focus()
        if self.quit_after_stop:
            self.app.exit()

    def action_back(self) -> None:
        if self.running:
            self.confirm_stop()
        else:
            self.app.pop_screen()

    def confirm_stop(self, *, quit_app: bool = False) -> None:
        if self.is_import:
            self.app.notify("Wait for the import to finish")
            return
        if self.stop_requested and not quit_app:
            return
        prompt = "Stop the task and quit?" if quit_app else "Stop the task?"

        def stop(confirmed: bool | None) -> None:
            if confirmed:
                if self.running:
                    self.quit_after_stop = quit_app
                    self.stop_requested = True
                    self.query_one("#stop", Button).disabled = True
                    self._terminate()
                elif quit_app:
                    self.app.exit()

        self.app.push_screen(ConfirmScreen(prompt, "Stop and quit" if quit_app else "Stop"), stop)

    def _terminate(self) -> None:
        if self.process is not None and self.process.returncode is None:
            try:
                self.process.terminate()
            except ProcessLookupError:
                # The child can exit between checking its status and signaling it.
                pass


class FpvUploaderApp(App[None]):
    TITLE = "FPV Uploader"
    AUTO_FOCUS = "Button"
    BINDINGS = [Binding("ctrl+c,ctrl+q", "quit", "Quit", show=False, priority=True)]
    CSS = """
    Screen { padding: 1 2; }
    .title { text-style: bold; color: $accent; margin-bottom: 1; }
    .actions { height: auto; }
    .actions Button { min-width: 9; margin-right: 1; }
    .hint { margin-top: 1; color: $text-muted; }
    #home-status { background: $surface; padding: 1 2; margin-bottom: 1; }
    MenuScreen Button { width: 28; }
    #task-log { height: 1fr; }
    #task-status { margin-top: 1; }
    #import-done, #publish-now { display: none; }
    ConfirmScreen { align: center middle; }
    #confirmation { width: 56; max-width: 100%; height: auto; padding: 1 2; background: $surface; }
    #confirmation Static { margin-bottom: 1; }
    """

    def __init__(
        self, config_path: Path, command_for: Callable[[str, Path], list[str]] = cli_args
    ) -> None:
        super().__init__()
        self.config_path = config_path
        self.command_for = command_for

    def get_default_screen(self) -> Screen:
        return HomeScreen(self.config_path)

    def action_open_menu(self, menu: str) -> None:
        if isinstance(self.screen, TaskScreen):
            self.switch_screen(MenuScreen(menu))
        else:
            self.push_screen(MenuScreen(menu))

    def action_choose(self, action: str) -> None:
        if action == "import-erase":
            confirmation = ConfirmScreen(ERASE_WARNING, "Erase after import")
        elif action == "public":
            # Recount after an import or a change to the videos folder.
            try:
                count = _video_count(load_config(self.config_path))
            except (FpvError, OSError) as exc:
                self.notify(str(exc), severity="error", markup=False)
                return
            confirmation = ConfirmScreen(f"Publish {count} video(s) publicly on YouTube?", "Publish public")
        else:
            self._start_task(action)
            return

        def start(confirmed: bool | None) -> None:
            if confirmed:
                self._start_task(action)

        self.push_screen(confirmation, start)

    def _start_task(self, action: str) -> None:
        self.switch_screen(TaskScreen(action, self.command_for(action, self.config_path)))

    def action_quit(self) -> None:
        if isinstance(self.screen, TaskScreen) and self.screen.running:
            self.screen.confirm_stop(quit_app=True)
        elif not isinstance(self.screen, ConfirmScreen):
            self.exit()
