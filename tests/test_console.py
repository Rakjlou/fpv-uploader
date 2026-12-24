from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier

from fpv_uploader.console import ImportConsole, progress


class Terminal(StringIO):
    def isatty(self) -> bool:
        return True


def test_import_terminal_shares_one_line_and_clears_it_for_messages(monkeypatch) -> None:
    now = 0.0
    monkeypatch.setattr("fpv_uploader.console.time.monotonic", lambda: now)
    stream = Terminal()
    display = ImportConsole(stream)
    video = display.progress("Video", "B")
    blackbox = display.progress("Blackbox", "B")
    ready = Barrier(2)
    now = 2.0

    def copy():
        video(50, 100)
        ready.wait(timeout=5)

    def download():
        ready.wait(timeout=5)
        blackbox(25, 100)
        display.message("Verified a blackbox read")

    with ThreadPoolExecutor(max_workers=2) as workers:
        card = workers.submit(copy)
        drone = workers.submit(download)
        card.result(timeout=5)
        drone.result(timeout=5)

    video(100, 100)
    blackbox(100, 100)
    lines = stream.getvalue().split("\n")
    shared = next(line for line in lines[0].split("\r") if "|" in line)
    assert "Video " in shared and " 50%" in shared and "Blackbox " in shared and " 25%" in shared
    assert "0:02 remaining" in shared and "0:06 remaining" in shared
    assert lines[0].endswith("\rVerified a blackbox read")
    assert "Blackbox " in lines[1] and "100%" in lines[1]


def test_import_redirected_output_keeps_decile_lines() -> None:
    stream = StringIO()
    display = ImportConsole(stream)
    video = display.progress("Video")
    blackbox = display.progress("Blackbox")
    for done in range(101):
        video(done, 100)
        blackbox(done, 100)
    assert "\r" not in stream.getvalue()
    assert stream.getvalue().splitlines() == [
        f"    {label}: {percent:3d}%"
        for percent in range(0, 101, 10)
        for label in ("Video", "Blackbox")
    ]


def test_render_keeps_single_bar() -> None:
    stream = Terminal()
    progress("Rendering", "frames", stream)(12, 12)
    assert stream.getvalue().startswith("\r    Rendering      " + "█" * 24)
    assert "100%  12/12 frames" in stream.getvalue()
    assert stream.getvalue().endswith("\n")
