"""Drive the menu with Textual's Pilot and harmless Python child processes."""

import asyncio
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import Button, Log, Static

from fpv_uploader import cli, msp, tui

TASK_TIMEOUT_SECONDS = 5


@pytest.fixture
def local_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    videos = tmp_path / "videos"
    videos.mkdir()
    (videos / "PICT0001.AVI").touch()
    monkeypatch.setattr(msp, "stm32_ports", lambda: [])
    monkeypatch.setattr(tui.importer, "find_dvr_videos", lambda cfg: (tmp_path / "card", []))
    return config


def test_cli_args(tmp_path: Path) -> None:
    action = "dry-run"
    config = tmp_path / "custom config.yaml"
    assert tui.cli_args(action, config) == [
        sys.executable, "-u", "-m", "fpv_uploader.cli", *tui.TASKS[action][1], "--config", str(config),
    ]


def _app(
    config: Path, script: str = "print('Test output')"
) -> tuple[tui.FpvUploaderApp, list[list[str]]]:
    commands = []

    def command_for(action: str, config_path: Path) -> list[str]:
        commands.append([*tui.TASKS[action][1], "--config", str(config_path)])
        return [sys.executable, "-u", "-c", script]

    return tui.FpvUploaderApp(config, command_for), commands


async def _wait_until(pilot: Pilot[None], condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(TASK_TIMEOUT_SECONDS):
        while not condition():
            await pilot.pause()


async def _click_when_ready(pilot: Pilot[None], app: tui.FpvUploaderApp, selector: str) -> None:
    # Textual ignores button clicks during its 0.2 s "-active" press effect.
    await _wait_until(pilot, lambda: not app.screen.query_one(selector, Button).has_class("-active"))
    await pilot.click(selector)


def _text(app: tui.FpvUploaderApp, selector: str) -> str:
    return app.screen.query_one(selector, Static).render().plain


def test_import_erase_requires_confirmation(local_config: Path) -> None:
    async def drive() -> None:
        app, commands = _app(local_config)
        async with app.run_test() as pilot:
            await pilot.click("#import")
            assert app.screen.focused.id == "import-keep"
            await pilot.click("#import-erase")
            assert app.screen.focused.id == "cancel"
            assert not commands
            await pilot.press("enter")
            assert isinstance(app.screen, tui.MenuScreen)
            assert not commands

            await _click_when_ready(pilot, app, "#import-erase")
            await pilot.click("#confirm")
            await _wait_until(pilot, lambda: _text(app, "#task-status") == "Done")
            assert commands == [["import", "--config", str(local_config)]]
            assert _text(app, "#import-done") == tui.IMPORT_DONE
            await pilot.click("#publish-now")
            assert app.screen.focused.id == "dry-run"
            await pilot.click("#back")
            assert isinstance(app.screen, tui.HomeScreen)

    asyncio.run(drive())


def test_public_publish_requires_confirmation(local_config: Path) -> None:
    async def drive() -> None:
        app, commands = _app(local_config)
        async with app.run_test() as pilot:
            await pilot.click("#publish")
            assert app.screen.focused.id == "dry-run"
            await pilot.click("#public")
            assert _text(app, "#confirmation Static") == "Publish 1 video(s) publicly on YouTube?"
            assert app.screen.focused.id == "cancel"
            assert not commands
            await pilot.press("escape")
            assert isinstance(app.screen, tui.MenuScreen)
            assert not commands

            await _click_when_ready(pilot, app, "#public")
            await pilot.click("#confirm")
            await _wait_until(pilot, lambda: _text(app, "#task-status") == "Done")
            assert commands == [["run", "--config", str(local_config)]]

    asyncio.run(drive())


def test_failed_task_logs_stdout_and_stderr(local_config: Path) -> None:
    async def drive() -> None:
        app, commands = _app(
            local_config,
            "import sys; print('Rendering — 10%'); "
            "sys.stderr.buffer.write(b'Bad bytes: \\xff\\n'); sys.exit(7)",
        )
        async with app.run_test() as pilot:
            await pilot.click("#publish")
            await pilot.press("enter")
            await _wait_until(pilot, lambda: _text(app, "#task-status") == "Failed (exit code 7)")
            assert app.screen.query_one(Log).lines == ["Rendering — 10%", "Bad bytes: �", ""]
            assert commands == [["run", "--dry-run", "--config", str(local_config)]]
            assert not app.screen.query_one("#back", Button).disabled

    asyncio.run(drive())


def test_log_preserves_long_lines_and_unterminated_output(local_config: Path) -> None:
    async def drive() -> None:
        long_line = "a" * (tui.OUTPUT_CHUNK_BYTES + 1)
        app, _ = _app(local_config, f"print('a' * {len(long_line)}); print('end', end='')")
        async with app.run_test() as pilot:
            await pilot.click("#publish")
            await pilot.press("enter")
            await _wait_until(pilot, lambda: _text(app, "#task-status") == "Done")
            assert app.screen.query_one(Log).lines == [long_line, "end"]

    asyncio.run(drive())


@pytest.mark.parametrize("key", [None, "R"], ids=["button", "shift-r"])
def test_home_refresh_updates_drone_status(
    local_config: Path, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    ports: list[str] = []
    monkeypatch.setattr(msp, "stm32_ports", lambda: ports)

    async def drive() -> None:
        app, _ = _app(local_config)
        async with app.run_test() as pilot:
            assert "Drone: not detected" in _text(app, "#home-status")
            ports.append("/dev/ttyACM0")
            if key is None:
                await pilot.click("#refresh")
            else:
                await pilot.press(key)
            assert "Drone: detected" in _text(app, "#home-status")

    asyncio.run(drive())


def test_home_can_refresh_after_missing_config(local_config: Path) -> None:
    local_config.unlink()

    async def drive() -> None:
        app, commands = _app(local_config)
        async with app.run_test() as pilot:
            assert "Configuration file missing" in _text(app, "#home-status")
            for name in ("import", "publish", "tools"):
                assert app.screen.query_one(f"#{name}", Button).disabled
            assert not app.screen.query_one("#refresh", Button).disabled
            assert not app.screen.query_one("#quit", Button).disabled
            assert not commands

            local_config.write_text("{}", encoding="utf-8")
            await pilot.press("r")
            assert "Drone: not detected" in _text(app, "#home-status")
            assert "Videos to publish: 1" in _text(app, "#home-status")
            assert "YouTube: not authorized (a browser will open)" in _text(app, "#home-status")
            assert not app.screen.query_one("#publish", Button).disabled

    asyncio.run(drive())


@pytest.mark.parametrize("quit_app", [False, True])
def test_running_task_can_be_stopped(local_config: Path, quit_app: bool) -> None:
    async def drive() -> None:
        app, _ = _app(local_config, "import time; print('Started'); time.sleep(10)")
        async with app.run_test() as pilot:
            await pilot.click("#tools")
            await pilot.click("#sync")
            task = app.screen
            log = task.query_one(Log)
            await _wait_until(pilot, lambda: "Started" in log.lines)
            assert _text(app, "#task-status") == "Running…"
            assert task.query_one("#back", Button).disabled

            await pilot.press("ctrl+q" if quit_app else "escape")
            assert app.screen.focused.id == "cancel"
            await pilot.press("enter")
            assert task.running
            await pilot.press("ctrl+q" if quit_app else "escape")
            await pilot.click("#confirm")
            await _wait_until(pilot, lambda: not task.running)
            assert task.process.returncode not in (0, None)
            assert log.lines == ["Started", "You can resume the run safely."]
            if quit_app:
                assert app.return_code == 0
            else:
                await pilot.click("#back")
                assert isinstance(app.screen, tui.HomeScreen)

    asyncio.run(drive())


def test_running_import_refuses_to_stop_or_quit(local_config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    release = local_config.with_name("finish-import")
    notifications = []

    async def drive() -> None:
        app, _ = _app(
            local_config,
            f"import time; from pathlib import Path\n"
            f"for _ in range(500):\n"
            f"    if Path({str(release)!r}).exists(): break\n"
            f"    time.sleep(0.01)",
        )
        monkeypatch.setattr(app, "notify", notifications.append)
        async with app.run_test() as pilot:
            await pilot.click("#import")
            await pilot.press("enter")
            try:
                assert not app.screen.query("#stop")
                await pilot.press("escape", "ctrl+q")
                assert notifications == ["Wait for the import to finish"] * 2
                assert _text(app, "#task-status") == "Running…"
            finally:
                release.touch()
            await _wait_until(pilot, lambda: _text(app, "#task-status") == "Done")

    asyncio.run(drive())


def test_cli_launches_tui_without_loading_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "missing.yaml"
    launched = []

    def run(app: tui.FpvUploaderApp) -> None:
        launched.append(app.config_path)

    monkeypatch.setattr(cli, "load_config", lambda path: pytest.fail("The TUI loads its own config"))
    monkeypatch.setattr(tui.FpvUploaderApp, "run", run)
    assert cli.main(["tui", "--config", str(config)]) == 0
    assert launched == [config]
