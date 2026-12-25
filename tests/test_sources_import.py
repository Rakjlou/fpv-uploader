import signal
import struct
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from subprocess import CompletedProcess
from threading import Barrier, Event, get_ident

import pytest
import serial

from fpv_uploader import importer, msp as msp_module
from fpv_uploader.config import Config, render_description
from fpv_uploader.errors import FpvError
from fpv_uploader.media import natural_key
from fpv_uploader.msp import _crc8_dvb_s2, Msp, MspDisconnected, MspError
from fpv_uploader.sources import discover, output_name, scan

from test_blackbox import build_log


def make_cfg(tmp_path: Path) -> Config:
    cfg = Config(videos_dir=tmp_path / "videos", done_dir=tmp_path / "done")
    cfg.videos_dir.mkdir()
    return cfg


def touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_discover_files_and_flight_folders(tmp_path: Path) -> None:
    cfg = make_cfg(tmp_path)
    touch(cfg.videos_dir / "PICT2.AVI")
    touch(cfg.videos_dir / "notes.txt")
    touch(cfg.videos_dir / "flight_b" / "PICT0001.AVI")
    touch(cfg.videos_dir / "flight_b" / "btfl_001.bbl")
    touch(cfg.videos_dir / "flight_b" / "padding.txt")
    touch(cfg.videos_dir / "flight_a" / "PICT0001.AVI")
    touch(cfg.videos_dir / "flight_a" / "PICT0002.AVI")
    (cfg.videos_dir / "empty").mkdir()

    sources, notes = discover(cfg)
    assert [(s.relative, len(s.logs)) for s in sources] == [
        ("flight_a/PICT0001.AVI", 0), ("flight_a/PICT0002.AVI", 0), ("flight_b/PICT0001.AVI", 1), ("PICT2.AVI", 0)]
    assert [s.output_name for s in sources] == ["flight_a_PICT0001", "flight_a_PICT0002", "flight_b_PICT0001", "PICT2"]
    assert notes == ["empty: skipped folder with no video files"]
    assert output_name("flight_b/PICT0001.AVI") == "flight_b_PICT0001"


def test_discover_ignores_hidden_entries(tmp_path: Path) -> None:
    cfg = make_cfg(tmp_path)
    touch(cfg.videos_dir / "._PICT0001.AVI")
    touch(cfg.videos_dir / ".DS_Store")
    touch(cfg.videos_dir / ".flight" / "blackbox.bbl")
    folder = cfg.videos_dir / "flight"
    video = touch(folder / "PICT0001.AVI")
    log = touch(folder / "blackbox.bbl")
    touch(folder / "._PICT0001.AVI")
    touch(folder / "._blackbox.bbl")
    touch(folder / ".DS_Store")
    (folder / ".metadata").mkdir()

    sources, notes = discover(cfg)

    assert [(s.video, s.folder, s.logs) for s in sources] == [(video, folder, [log])]
    assert notes == []


@pytest.mark.parametrize("videos", [0, 2])
def test_discover_rejects_inconsistent_flight_folder(tmp_path: Path, videos: int) -> None:
    cfg = make_cfg(tmp_path)
    touch(cfg.videos_dir / "PICT1.AVI")
    for k in range(videos):
        touch(cfg.videos_dir / "flight" / f"PICT000{k}.AVI")
    touch(cfg.videos_dir / "flight" / "btfl_001.bbl")
    with pytest.raises(FpvError, match="Nothing was processed") as exc:
        discover(cfg)
    if videos:
        assert "fpv-uploader link flight" in str(exc.value)


def test_scan_returns_usable_sources_alongside_link_folders_and_errors(tmp_path, monkeypatch) -> None:
    cfg = make_cfg(tmp_path)
    ready = touch(cfg.videos_dir / "PICT1.AVI")
    linkable = cfg.videos_dir / "linkable"
    touch(linkable / "PICT1.AVI")
    touch(linkable / "PICT2.AVI")
    touch(linkable / "blackbox.bbl")
    invalid = cfg.videos_dir / "no-video"
    touch(invalid / "blackbox.bbl")
    blocked = cfg.videos_dir / "blocked"
    blocked.mkdir()
    (cfg.videos_dir / "empty").mkdir()
    iterdir = Path.iterdir

    def read(path):
        if path == blocked:
            raise PermissionError("test folder is unreadable")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", read)
    result = scan(cfg)
    assert [item.video for item in result.sources] == [ready]
    assert result.needs_link == [linkable]
    assert result.notes == ["empty: skipped folder with no video files"]
    assert list(result.errors) == [blocked, invalid]
    assert "unreadable" in str(result.errors[blocked])
    assert "no video" in str(result.errors[invalid])
    with pytest.raises(FpvError, match="unreadable"):
        discover(cfg)


def test_scan_reports_an_unavailable_videos_directory(tmp_path: Path) -> None:
    cfg = Config(videos_dir=tmp_path / "missing")
    result = scan(cfg)
    assert not result.sources and not result.notes and not result.needs_link
    assert "Cannot read videos folder" in str(result.errors[cfg.videos_dir])
    with pytest.raises(FpvError, match="Cannot read videos folder"):
        discover(cfg)


def test_description_places_chapters() -> None:
    cfg = Config()
    description = render_description(cfg, 25, [], "0:00 Intro\n0:12 Flight 1")
    assert description.endswith("\n\nChapters:\n0:00 Intro\n0:12 Flight 1\n")
    cfg.description_template = "{chapters}\n---\n{tracklist}"
    assert render_description(cfg, 25, [], "0:00 Intro").startswith("Chapters:\n0:00 Intro\n---")
    assert render_description(cfg, 25, []) == "\n---\n"


def test_macos_removable_roots_excludes_system_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    volumes = tmp_path / "Volumes"
    card = volumes / "DVR"
    card.mkdir(parents=True)
    (volumes / "folder").mkdir()
    try:
        (volumes / "Macintosh HD").symlink_to("/", target_is_directory=True)
    except OSError:
        pytest.skip("Creating symlinks is not permitted on this system.")
    # Temporary folders are not mount points: simulate the card's mount, keep the real check for the rest.
    is_mount = Path.is_mount
    monkeypatch.setattr(Path, "is_mount", lambda path: path == card or is_mount(path))
    monkeypatch.setattr(importer.sys, "platform", "darwin")
    monkeypatch.setattr(importer, "MACOS_VOLUMES", volumes)

    assert importer._removable_roots() == [card]


def test_macos_removable_roots_missing_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(importer.sys, "platform", "darwin")
    monkeypatch.setattr(importer, "MACOS_VOLUMES", tmp_path / "missing")

    assert importer._removable_roots() == []


def test_find_dvr_videos_ignores_hidden_files(tmp_path: Path) -> None:
    card = tmp_path / "card"
    video = touch(card / "DCIM" / "100DSCIM" / "PICT0001.AVI")
    touch(video.with_name("._PICT0001.AVI"))
    touch(video.parent / ".DS_Store")

    assert importer.find_dvr_videos(Config(), card) == (card, [video])


# ------------------------------------------------------------------------------------------- MSP and import
class FakeSerial:
    """Simulate a Betaflight controller that replies to MSP v2 frames."""

    def __init__(self, flash: bytes):
        self.flash = bytearray(flash)
        self.pending = bytearray()
        self.timeout = 2.0
        self.erased = False
        self.closed = False

    def reset_input_buffer(self) -> None:
        self.pending.clear()

    def close(self) -> None:
        self.closed = True

    def write(self, frame: bytes) -> None:
        assert not self.closed
        assert frame[:3] == b"$X<"
        _, cmd, size = struct.unpack("<BHH", frame[3:8])
        payload = frame[8:8 + size]
        assert frame[8 + size] == _crc8_dvb_s2(frame[3:8 + size])
        if cmd == 2:
            reply = b"BTFL"
        elif cmd == 3:
            reply = bytes([26, 6, 0])
        elif cmd == 70:
            reply = struct.pack("<BIII", 3, 256, 16 << 20, len(self.flash))
        elif cmd == 71:
            address, length, _ = struct.unpack("<IHB", payload)
            data = bytes(self.flash[address:address + length])
            reply = struct.pack("<IHB", address, len(data), 0) + data
        elif cmd == 72:
            self.flash.clear()
            self.erased = True
            return  # no response during erase
        else:
            raise AssertionError(cmd)
        header = struct.pack("<BHH", 0, cmd, len(reply))
        self.pending += b"$X>" + header + reply + bytes([_crc8_dvb_s2(header + reply)])

    def read(self, n: int) -> bytes:
        data = bytes(self.pending[:n])
        del self.pending[:n]
        return data


def fake_msp(flash: bytes) -> Msp:
    msp = Msp.__new__(Msp)
    msp.serial = FakeSerial(flash)
    msp.port = "COM9"
    return msp


def test_msp_download_and_erase(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fpv_uploader.msp.time.sleep", lambda _: None)
    flash = bytes(range(256)) * 50
    msp = fake_msp(flash)
    assert msp.identify() == "BTFL 26.6.0"
    assert msp.flash_summary().used == len(flash)
    seen = []
    assert msp.download_flash(len(flash), lambda done, total: seen.append(done)) == flash
    assert seen[-1] == len(flash) and len(seen) == 4
    msp.erase_flash()
    assert msp.serial.erased and msp.flash_summary().used == 0


def test_unplugged_drone_stops_download_and_erase(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fpv_uploader.msp.time.sleep", lambda _: None)
    msp = fake_msp(b"x" * 10_000)

    def gone(_: int) -> bytes:
        raise serial.SerialException("device disconnected")

    monkeypatch.setattr(msp.serial, "read", gone)
    with pytest.raises(MspDisconnected, match="Lost the connection"):
        msp.download_flash(10_000)
    with pytest.raises(MspDisconnected, match="Lost the connection"):
        msp.erase_flash()


@pytest.fixture
def import_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = make_cfg(tmp_path)
    card = tmp_path / "card"
    video = touch(card / "DCIM" / "100DSCIM" / "PICT0001.AVI", b"video" * 1000)
    log, _ = build_log()
    msp = fake_msp(log)
    monkeypatch.setattr(importer, "find_flight_controller", lambda port: (msp, "BTFL 26.6.0"))
    monkeypatch.setattr("fpv_uploader.msp.time.sleep", lambda _: None)
    monkeypatch.setattr(Path, "is_mount", lambda _: False)
    monkeypatch.setattr(importer.subprocess, "run", lambda *args, **kwargs: pytest.fail("Unexpected diskutil call"))
    return cfg, card, video, msp, log


def test_opening_a_busy_port_raises_port_busy(monkeypatch) -> None:
    from errno import EBUSY

    def busy(*args, **kwargs):
        raise serial.SerialException(EBUSY, "Cannot open the fixture port")

    monkeypatch.setattr(serial, "Serial", busy)
    with pytest.raises(msp_module.PortBusy):
        Msp("fixture-port")


def test_import_copies_verifies_then_wipes(import_setup) -> None:
    cfg, card, video, msp, log = import_setup
    messages: list[str] = []
    result = importer.run_import(cfg, card=card, out=messages.append)
    folder = result.folder
    assert not result.needs_link
    assert folder.name.startswith("flight_")
    assert (folder / "PICT0001.AVI").read_bytes() == b"video" * 1000
    assert (folder / "blackbox.bbl").read_bytes() == log
    assert not video.exists()
    assert msp.serial.erased and msp.serial.closed
    assert "Drone: safe to unplug" in messages
    assert messages[-1] == f"Import complete: {folder}"


@pytest.mark.parametrize(("saved", "keep_flash"), [(False, False), (True, False), (True, True)])
def test_selected_import_deletes_only_selected_and_guards_flash(import_setup, saved, keep_flash) -> None:
    cfg, card, video, msp, log = import_setup
    skipped = touch(video.with_name("PICT0002.AVI"), b"new clip")
    if saved:
        touch(cfg.done_dir / "previous" / "2_101DSCIM_pict0002.avi", b"new clip")
    messages, events = [], []
    with ThreadPoolExecutor(max_workers=1) as worker:
        result = worker.submit(importer.run_import, cfg, card=card, videos=[video],
                               out=messages.append, event=events.append, keep_flash=keep_flash).result()
    assert sorted(path.name for path in result.folder.iterdir()) == [video.name, "blackbox.bbl"]
    assert (result.folder / "blackbox.bbl").read_bytes() == log
    assert not result.needs_link
    assert not video.exists() and skipped.exists()
    erased_flash = saved and not keep_flash
    assert msp.serial.erased is erased_flash
    assert events == [importer.ClipDeleted(video)] + ([importer.FlashEmpty()] if erased_flash else [])
    assert any("unimported videos" in message for message in messages) is not saved


@pytest.mark.parametrize("selection", [[], [Path("outside.AVI")]])
def test_import_rejects_empty_or_off_card_selection(import_setup, selection) -> None:
    cfg, card, video, msp, _ = import_setup
    with pytest.raises(FpvError, match="Nothing was erased"):
        importer.run_import(cfg, card=card, videos=selection)
    assert video.exists() and not msp.serial.erased and not msp.serial.closed
    assert list(cfg.videos_dir.iterdir()) == []


def test_already_imported_matches_visible_files_by_name_and_size_at_one_level(import_setup, monkeypatch) -> None:
    cfg, _, video, _, _ = import_setup
    other = touch(video.with_name("PICT0002.AVI"), b"b")
    touch(cfg.videos_dir / video.name, b"wrong size")
    touch(cfg.videos_dir / ".staging.part" / video.name, video.read_bytes())
    touch(cfg.done_dir / "outer" / "inner" / video.name, video.read_bytes())
    touch(cfg.done_dir / f"no-underscore{video.name}", video.read_bytes())
    touch(cfg.videos_dir / other.name, b"b")
    assert not importer.already_imported(cfg, video)
    assert importer.already_imported(cfg, other)
    folder = cfg.done_dir / "archive"
    touch(folder / f"100DSCIM_{video.name.lower()}", video.read_bytes())
    index = importer.imported_video_index(cfg)

    def unexpected_scan(_):
        pytest.fail("Re-read a directory for the same batch")

    monkeypatch.setattr(Path, "iterdir", unexpected_scan)
    assert importer.already_imported(cfg, video, index=index)
    assert importer.already_imported(cfg, other, index=index)


@pytest.mark.parametrize("fail", [False, True])
def test_reports_device_phases_at_safe_boundaries(import_setup, monkeypatch, fail) -> None:
    cfg, card, video, msp, _ = import_setup
    monkeypatch.setattr(importer.sys, "platform", "darwin")
    monkeypatch.setattr(Path, "is_mount", lambda path: path == card)
    ejected = Event()
    phases = {device: [] for device in importer.Device}
    phase = importer.Phase

    def eject(args, **kwargs):
        ejected.set()
        return CompletedProcess(args, 0)

    def status(device, current):
        phases[device].append(current)
        if current == phase.SAFE:
            if device == importer.Device.CARD:
                assert ejected.is_set()
            else:
                assert msp.serial.closed and msp.serial.erased
        if current == phase.ERASING:
            assert all(phase.VERIFIED in seen for seen in phases.values())

    def fail_erase(**kwargs):
        raise MspError("Flash erase timed out")

    monkeypatch.setattr(importer.subprocess, "run", eject)
    if fail:
        monkeypatch.setattr(msp, "erase_flash", fail_erase)
        with pytest.raises(FpvError, match="Flash erase timed out"):
            importer.run_import(cfg, card=card, status=status)
    else:
        importer.run_import(cfg, card=card, status=status)
    assert not video.exists() and msp.serial.closed
    busy = [phase.COPYING, phase.VERIFYING, phase.VERIFIED, phase.ERASING]
    assert phases[importer.Device.CARD] == [*busy, phase.SAFE]
    assert phases[importer.Device.DRONE] == (busy if fail else [*busy, phase.SAFE])


@pytest.mark.parametrize("fail", [False, True])
def test_probe_drone_reads_summary_and_always_closes(import_setup, monkeypatch, fail) -> None:
    _, _, _, msp, log = import_setup

    def find(port):
        assert port == msp.port
        return msp, "BTFL 26.6.0"

    def fail_summary():
        raise MspError("Cannot read flash")

    monkeypatch.setattr(importer, "find_flight_controller", find)
    if fail:
        monkeypatch.setattr(msp, "flash_summary", fail_summary)
        with pytest.raises(MspError, match="Cannot read flash"):
            importer.probe_drone(msp.port)
    else:
        identity, summary = importer.probe_drone(msp.port)
        assert identity == "BTFL 26.6.0" and summary.used == len(log)
    assert msp.serial.closed and not msp.serial.erased


def test_import_keep_leaves_sources(import_setup) -> None:
    cfg, card, video, msp, _ = import_setup
    importer.run_import(cfg, card=card, keep=True, out=lambda _: None)
    assert video.exists()
    assert not msp.serial.erased


def test_import_several_videos_and_preserves_case_insensitive_collisions(import_setup) -> None:
    cfg, card, video, msp, log = import_setup
    other = touch(card / "DCIM" / "101DSCIM" / "pict0001.avi", b"second")
    unique = touch(video.with_name("PICT0002.AVI"), b"third")
    ignore = touch(video.with_name("notes.txt"))
    result = importer.run_import(cfg, card=card, out=lambda _: None)
    paths = sorted(result.folder.iterdir(), key=lambda path: natural_key(path.name))

    assert [(path.name, path.read_bytes()) for path in paths] == [
        ("100DSCIM_PICT0001.AVI", b"video" * 1000),
        ("100DSCIM_PICT0002.AVI", b"third"),
        ("101DSCIM_pict0001.avi", b"second"),
        ("blackbox.bbl", log),
    ]
    assert all(not path.exists() for path in (video, other, unique))
    assert ignore.exists() and msp.serial.erased
    assert result.needs_link


def test_colliding_names_keep_nested_card_order_and_reserve_the_dump_name() -> None:
    videos = list(map(Path, [
        "DCIM/100DSCIM/BLACKBOX.BBL", "DCIM/100DSCIM/PICT1.AVI", "DCIM/101DSCIM/PICT2.AVI",
        "DCIM/nested/100DSCIM/pict1.avi",
    ]))
    names = importer._destination_names(videos)
    assert names == sorted(names, key=natural_key)
    assert len({name.casefold() for name in [*names, "blackbox.bbl"]}) == len(videos) + 1
    assert importer._destination_names(videos[:2]) == ["100DSCIM_BLACKBOX.BBL", "100DSCIM_PICT1.AVI"]


def test_import_keeps_everything_when_copy_check_fails(import_setup, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, card, video, msp, _ = import_setup
    monkeypatch.setattr(importer, "file_sha256", lambda path, **kwargs: "bad")
    with pytest.raises(FpvError, match="does not match"):
        importer.run_import(cfg, card=card, out=lambda _: None)
    assert video.exists() and not msp.serial.erased


def test_import_leaves_an_existing_empty_target_in_place(import_setup) -> None:
    cfg, card, video, msp, _ = import_setup

    def out(message):
        if message.startswith("Flight folder: "):
            Path(message.removeprefix("Flight folder: ")).mkdir()

    with pytest.raises(FpvError, match="Target already exists"):
        importer.run_import(cfg, card=card, out=out)

    folder, = cfg.videos_dir.iterdir()
    assert folder.name.startswith("flight_") and list(folder.iterdir()) == []
    assert video.exists() and not msp.serial.erased


def test_import_workers_overlap_and_verify_before_erasing(import_setup, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, card, video, msp, _ = import_setup
    synchronize = Barrier(2)
    copied = Event()
    flash_verified = Event()
    worker_ids = set()
    read_logs = importer.read_logs
    erase_flash = msp.erase_flash
    unlink = Path.unlink

    def progress(device):
        def update(done, total):
            worker_ids.add(get_ident())
            synchronize.wait(timeout=5)

        return update

    def out(message):
        if "Copy verified" in message:
            copied.set()
        if "decoding verified" in message:
            flash_verified.set()

    def verify(path, **kwargs):
        assert copied.wait(5)
        assert video.exists() and msp.serial.flash and not msp.serial.erased
        assert discover(cfg) == ([], [])
        return read_logs(path, **kwargs)

    def delete(path, *args, **kwargs):
        assert flash_verified.is_set()
        return unlink(path, *args, **kwargs)

    def erase(**kwargs):
        assert flash_verified.is_set() and not video.exists()
        erase_flash(**kwargs)

    monkeypatch.setattr(importer, "read_logs", verify)
    monkeypatch.setattr(Path, "unlink", delete)
    monkeypatch.setattr(msp, "erase_flash", erase)
    importer.run_import(cfg, card=card, out=out, progress=progress)
    assert len(worker_ids) == 2 and get_ident() not in worker_ids
    assert not video.exists() and msp.serial.erased


@pytest.mark.parametrize("failure", ["Video", "Blackbox", "Ctrl+C", "caller"])
def test_interrupt_cancels_active_workers_and_joins_before_cleanup(
    import_setup, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    cfg, card, video, msp, log = import_setup
    msp.serial.flash.extend(b"\xff" * msp_module.CHUNK)
    monkeypatch.setattr(importer, "COPY_CHUNK", 1024)
    synchronize = Barrier(3 if failure in {"Ctrl+C", "caller"} else 2)
    cancelled = Event()
    stopped = set()
    error = KeyboardInterrupt() if failure == "Ctrl+C" else FpvError(f"{failure} failed")

    def progress(device):
        def update(done, total):
            assert done < total  # Cancellation must stop the worker before its next chunk.
            synchronize.wait(timeout=5)
            if device.value == failure:
                raise error
            assert cancelled.wait(5)
            assert not msp.serial.closed
            assert list(cfg.videos_dir.iterdir())
        return update

    def watch(operation, name):
        def wrapped(*args, **kwargs):
            try:
                return operation(*args, **kwargs)
            except FpvError as exc:
                if str(exc) == "Import cancelled. Nothing was erased.":
                    stopped.add(name)
                raise
        return wrapped

    if failure in {"Ctrl+C", "caller"}:
        wait = importer.wait

        def interrupt(futures, *, timeout, return_when=None):
            assert 0 < timeout <= 0.1
            if return_when is None:
                return wait(futures, timeout=timeout)
            synchronize.wait(timeout=5)
            if failure == "Ctrl+C":
                raise error
            cancelled.set()
            return wait(futures, timeout=timeout, return_when=return_when)
        monkeypatch.setattr(importer, "wait", interrupt)
    monkeypatch.setattr(importer, "_copy_verified", watch(importer._copy_verified, "Video"))
    monkeypatch.setattr(importer, "_download_logs", watch(importer._download_logs, "Blackbox"))

    expected = KeyboardInterrupt if failure == "Ctrl+C" else importer.ImportFailure
    with pytest.raises(expected) as exc:
        importer.run_import(cfg, card=card, out=lambda _: None, progress=progress, cancelled=cancelled)
    if failure == "caller":
        assert str(exc.value) == "Import cancelled. Nothing was erased." and not exc.value.erased
    elif failure == "Ctrl+C":
        assert exc.value is error
    else:
        assert exc.value.__cause__ is error and not exc.value.erased
    assert stopped == {"Video", "Blackbox"} - {failure}
    assert list(cfg.videos_dir.iterdir()) == []
    assert video.exists() and msp.serial.flash.startswith(log) and not msp.serial.erased and msp.serial.closed


@pytest.mark.parametrize("when", ["before discovery", "before deletion", "Ctrl+C before deletion", "after first deletion"])
def test_import_honors_cancel_until_first_deletion(import_setup, when: str, request: pytest.FixtureRequest) -> None:
    cfg, card, video, msp, _ = import_setup
    # A shell starts background jobs with SIGINT ignored, so set the handler that a terminal run has.
    request.addfinalizer(partial(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler)))
    second = touch(video.with_name("PICT0002.AVI"))
    cancelled = Event()
    if when == "before discovery":
        cancelled.set()

    def out(message):
        if when == "before deletion" and message == "Preparing for the next flight":
            cancelled.set()
        if when == "Ctrl+C before deletion" and message == "Preparing for the next flight":
            signal.raise_signal(signal.SIGINT)
        if when == "after first deletion" and message.startswith("    Deleted"):
            cancelled.set()
            signal.raise_signal(signal.SIGINT)

    if when == "after first deletion":
        result = importer.run_import(cfg, card=card, out=out, cancelled=cancelled)
        assert cancelled.is_set() and result.needs_link
        assert not video.exists() and not second.exists() and msp.serial.erased
    else:
        with pytest.raises(FpvError, match=r"^Import cancelled\. Nothing was erased\.$"):
            importer.run_import(cfg, card=card, out=out, cancelled=cancelled)
        assert cancelled.is_set()
        assert video.exists() and second.exists() and not msp.serial.erased
        assert list(cfg.videos_dir.iterdir()) == []


def test_import_without_video_keeps_nothing(import_setup) -> None:
    cfg, card, video, msp, _ = import_setup
    video.unlink()
    with pytest.raises(FpvError, match="No video on the SD card"):
        importer.run_import(cfg, card=card, out=lambda _: None)
    assert list(cfg.videos_dir.iterdir()) == []
    assert not msp.serial.erased


def test_failed_card_deletion_keeps_verified_copies_and_flash(import_setup, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, card, video, msp, log = import_setup
    second = touch(video.with_name("PICT0002.AVI"), b"second")
    unlink = Path.unlink

    def fail_one(path, *args, **kwargs):
        if path == second:
            raise PermissionError("test card is read-only")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_one)
    with pytest.raises(importer.ImportFailure, match="Cannot delete .*PICT0002.AVI") as exc:
        importer.run_import(cfg, card=card, out=lambda _: None)
    folder, = cfg.videos_dir.iterdir()
    assert exc.value.erased and f"Verified copies are in {folder}" in str(exc.value)
    assert not video.exists() and second.exists() and not msp.serial.erased
    assert (folder / video.name).read_bytes() == b"video" * 1000
    assert (folder / second.name).read_bytes() == b"second"
    assert (folder / "blackbox.bbl").read_bytes() == log


def test_import_without_blackbox_never_opens_drone(import_setup, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, card, video, _, _ = import_setup
    monkeypatch.setattr(importer, "find_flight_controller", lambda _: pytest.fail("Unexpected drone access"))
    messages = []
    folder = importer.run_import(cfg, card=card, no_blackbox=True, out=messages.append).folder
    assert [path.name for path in folder.iterdir()] == [video.name]
    assert not video.exists()
    assert not any("Drone:" in message for message in messages)


def test_import_empty_flash_has_no_dump_or_erase(import_setup) -> None:
    cfg, card, video, msp, _ = import_setup
    msp.serial.flash.clear()
    folder = importer.run_import(cfg, card=card).folder
    assert [path.name for path in folder.iterdir()] == [video.name]
    assert not video.exists() and not msp.serial.erased and msp.serial.closed


def test_import_invalid_blackbox_data_keeps_sources(import_setup) -> None:
    cfg, card, video, msp, log = import_setup
    msp.serial.flash[:] = log.replace(b"Data version:2", b"Data version:1")
    with pytest.raises(FpvError, match="Cannot read the downloaded blackbox logs"):
        importer.run_import(cfg, card=card)
    assert list(cfg.videos_dir.iterdir()) == []
    assert video.exists() and not msp.serial.erased and msp.serial.closed


def test_import_missing_drone_mentions_no_blackbox(import_setup, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, card, video, _, _ = import_setup

    def missing(port):
        raise MspError("No drone detected.")

    monkeypatch.setattr(importer, "find_flight_controller", missing)
    with pytest.raises(FpvError, match="No drone detected.*--no-blackbox"):
        importer.run_import(cfg, card=card)
    assert video.exists() and list(cfg.videos_dir.iterdir()) == []


def test_import_checks_combined_disk_space(import_setup, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, card, video, msp, log = import_setup
    second = touch(video.with_name("PICT0002.AVI"), b"second")
    needed = video.stat().st_size + second.stat().st_size + len(log)

    def disk_usage(path):
        assert path == cfg.videos_dir
        return type("DiskUsage", (), {"free": needed - 1})()

    monkeypatch.setattr(importer.shutil, "disk_usage", disk_usage)
    monkeypatch.setattr(importer, "_fill_flight_folder", lambda *args: pytest.fail("Unexpected device transfer"))
    with pytest.raises(FpvError, match=f"Not enough free space.*Need {needed:,} bytes"):
        importer.run_import(cfg, card=card)
    assert video.exists() and second.exists() and not msp.serial.erased and msp.serial.closed
    assert list(cfg.videos_dir.iterdir()) == []


@pytest.mark.parametrize("outcome", ["success", "failure", "unavailable", "not a mount", "Windows"])
def test_import_card_eject_messages(import_setup, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    cfg, card, video, msp, _ = import_setup
    monkeypatch.setattr(importer.sys, "platform", "win32" if outcome == "Windows" else "darwin")
    monkeypatch.setattr(Path, "is_mount", lambda root: root == card and outcome != "not a mount")
    calls = []

    def eject(args, **kwargs):
        assert args == ["diskutil", "eject", str(card)]
        assert not video.exists() and not msp.serial.erased
        calls.append(args)
        if outcome == "unavailable":
            raise FileNotFoundError("diskutil")
        return CompletedProcess(args, int(outcome == "failure"), stdout="", stderr="card is busy")

    monkeypatch.setattr(importer.subprocess, "run", eject)
    messages = []
    phases = []
    importer.run_import(cfg, card=card, out=messages.append, status=lambda device, phase: phases.append((device, phase)))
    assert bool(calls) == (outcome not in {"not a mount", "Windows"})
    assert ("SD card: safe to remove" in messages) == (outcome == "success")
    assert ((importer.Device.CARD, importer.Phase.SAFE) in phases) == (outcome == "success")
    assert ((importer.Device.CARD, importer.Phase.EJECT_REQUIRED) in phases) == (outcome != "success")
    assert ("SD card: eject it before removing it" in messages) == (outcome != "success")
    assert any("Warning: cannot eject" in message for message in messages) == (outcome in {"failure", "unavailable"})
    assert msp.serial.erased


def test_keep_ejects_verified_videos_while_blackbox_is_still_verifying(
    import_setup, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, card, video, msp, _ = import_setup
    monkeypatch.setattr(importer.sys, "platform", "darwin")
    monkeypatch.setattr(Path, "is_mount", lambda root: root == card)
    ejected = Event()
    read_logs = importer.read_logs

    def eject(args, **kwargs):
        folder, = cfg.videos_dir.iterdir()
        assert (folder / video.name).read_bytes() == video.read_bytes()
        assert not msp.serial.closed
        ejected.set()
        return CompletedProcess(args, 0)

    def verify(path, **kwargs):
        assert ejected.wait(5)
        return read_logs(path, **kwargs)

    monkeypatch.setattr(importer.subprocess, "run", eject)
    monkeypatch.setattr(importer, "read_logs", verify)
    importer.run_import(cfg, card=card, keep=True)
    assert ejected.is_set() and video.exists() and not msp.serial.erased and msp.serial.closed


@pytest.mark.parametrize("change", ["extra", "empty", "previous", "changed"])
def test_single_flight_rechecks_before_erasing(import_setup, change):
    cfg, card, video, msp, _ = import_setup
    if change == "empty":
        msp.serial.flash.clear()
    elif change == "extra":
        touch(video.with_name("PICT0002.AVI"), b"new")
    elif change == "previous":
        touch(cfg.done_dir / video.name, video.read_bytes())

    def status(device, phase):
        if change == "changed" and device == importer.Device.CARD and phase == importer.Phase.VERIFIED:
            video.write_bytes(b"replacement clip")

    with pytest.raises(FpvError):
        importer.run_import(cfg, card=card, videos=[video], single_flight=True, status=status)
    assert video.exists() and not msp.serial.erased


@pytest.mark.parametrize("change", ["replaced", "removed"])
def test_import_keeps_card_and_flash_when_the_card_changes(import_setup, change):
    cfg, card, video, msp, _ = import_setup
    second = touch(video.with_name("PICT0002.AVI"), b"second")

    def status(device, phase):
        if device == importer.Device.CARD and phase == importer.Phase.VERIFIED:
            if change == "replaced":
                second.write_bytes(b"another card's clip")
            else:
                second.unlink()

    with pytest.raises(importer.ImportFailure, match="card changed during the import") as exc:
        importer.run_import(cfg, card=card, status=status)
    folder, = cfg.videos_dir.iterdir()
    assert not exc.value.erased and video.exists() and not msp.serial.erased
    assert (folder / second.name).read_bytes() == b"second"
