"""Exercise the station against a temporary library and replace device and YouTube boundaries."""

import asyncio
from pathlib import Path
from threading import Event

import numpy as np
import pytest
from PIL import Image

from fpv_uploader import cli, importer, link, msp, pipeline, youtube
from fpv_uploader.config import load_config
from fpv_uploader.errors import FpvError
from fpv_uploader.render_sidecar import RenderTrack, save_sidecar
from fpv_uploader.state import State, VideoRecord, save_state
from fpv_uploader.sync import SyncError
from fpv_uploader.tui.app import import_caption
from fpv_uploader.tui.station import Station

TIMEOUT = 4


class Rig:
    def __init__(self, path, monkeypatch):
        self.config = path / "settings.yaml"
        self.config.write_text("playlist_id: flights\n", encoding="utf-8")
        self.cfg = load_config(self.config)
        self.cfg.videos_dir.mkdir()
        self.card = path / "card"
        self.card.mkdir()
        self.paths = [self.clip("PICT1.AVI")]
        self.card_scans = 0
        self.ports, self.probes = ["COM5"], []
        self.saved = set()
        self.imports, self.renders, self.uploads, self.resumes = [], [], [], []
        self.titles = []
        self.time = 10.0
        self.busy = False
        self.auth = True
        self.station = Station(self.config, clock=lambda: self.time)

        def probe(port):
            self.probes.append(port)
            if self.busy:
                raise msp.PortBusy("Device busy")
            return "BTFL", msp.FlashSummary(True, True, 16_000_000, 10_000_000)

        monkeypatch.setattr(msp, "stm32_ports", lambda: self.ports[:])
        monkeypatch.setattr(importer, "probe_drone", probe)
        monkeypatch.setattr(importer, "find_dvr_videos", self.list_card)
        monkeypatch.setattr(importer, "already_imported", lambda cfg, p, **kw: p in self.saved)
        monkeypatch.setattr(importer, "run_import", self.copy)
        monkeypatch.setattr(pipeline, "render_tracks", lambda cfg, out: [])
        monkeypatch.setattr(pipeline, "render_source", self.render)
        monkeypatch.setattr(pipeline, "_write_thumbnail", self.thumbnail)
        monkeypatch.setattr(pipeline, "publish_source", self.publish)
        monkeypatch.setattr("fpv_uploader.media.resolve_ffprobe", lambda _: Path("stub-ffprobe"))
        monkeypatch.setattr("fpv_uploader.media.resolve_binaries", lambda _: (Path("stub-ffmpeg"), Path("stub-ffprobe")))
        monkeypatch.setattr("fpv_uploader.media.video_duration", lambda *_: 75.0)
        monkeypatch.setattr(youtube, "authorization", lambda _: "ready" if self.auth else "authorization needed")
        monkeypatch.setattr(youtube, "connect", self.connect)

    def clip(self, name):
        path = self.card / name
        path.write_text(name, encoding="utf-8")
        return path

    def list_card(self, cfg, card=None):
        self.card_scans += 1
        if not self.card:
            raise FpvError("No DVR SD card detected.")
        return self.card, [p for p in self.paths if p.exists()]

    def copy(self, cfg, *, videos, status, progress, **options):
        self.imports.append(options | {"videos": videos})
        folder = cfg.videos_dir / "flight"
        folder.mkdir(exist_ok=True)
        for device in importer.Device:
            if device == importer.Device.DRONE and options["no_blackbox"]:
                break
            status(device, importer.Phase.COPYING)
            progress(device)(8, 8)
            status(device, importer.Phase.VERIFIED)
        for p in videos:
            (folder / p.name).write_bytes(p.read_bytes())
            self.saved.add(p)
        with_logs = not options["no_blackbox"]
        if with_logs:
            (folder / "blackbox.bbl").touch()
        status(importer.Device.CARD, importer.Phase.SAFE)
        if with_logs:
            status(importer.Device.DRONE, importer.Phase.SAFE)
        return importer.ImportResult(folder, with_logs and len(videos) > 1)

    def render(self, cfg, item, digest, *, observer, thumbnail_index=None, **options):
        self.renders.append((cfg, item))
        observer.stage("FRAMES" if item.logs else "COPY")
        if item.logs:
            observer.progress(10, 10)
        observer.stage("VERIFY")
        output = pipeline.render_path(cfg, item.output_name)
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"verified MOV")
        sidecar = save_sidecar(output, cfg, digest, tracks=[RenderTrack("stub", "Test Track", "Test Artist")],
                               audio_cursor=0, chapters="", output_duration=75, timeline=None)
        if thumbnail_index is not None:
            observer.stage("THUMBNAIL")
            self.thumbnail(cfg, item, output, thumbnail_index, sidecar, None)
        return sidecar

    @staticmethod
    def thumbnail(cfg, source, rendered, index, sidecar, binaries):
        Image.new("RGB", (16, 9), "#608858").save(pipeline.thumbnail_path(rendered))

    def connect(self, cfg, *, interactive=False):
        if interactive:
            self.auth = True
        assert self.auth
        return self

    def channel_title(self):
        return "Test Pilot"

    def list_my_playlists(self):
        return [{"id": "flights", "title": "Test Flights"}]

    def playlist_titles(self, playlist):
        assert playlist == "flights"
        return self.titles

    def publish(self, cfg, item, digest, *, state, state_path, privacy, preview, sidecar, observer, **kw):
        if record := state.videos.get(digest):
            self.resumes.append(record.pending)
        else:
            index = pipeline.preview_publish(cfg, sidecar, self.titles, state).index
            if index != preview.index:
                raise pipeline.StalePublishPreview(f"Flight number changed from {preview.index} to {index}.")
            observer.stage("UPLOAD")
            self.uploads.append((privacy, preview))
            observer.progress(12, 12)
            record = VideoRecord(item.relative, index, preview.title, "uploaded", None, [], "")
            state.videos[digest] = record
            save_state(state_path, state)
        observer.stage("THUMBNAIL")
        record.thumbnail_set = True
        observer.stage("PLAYLIST")
        record.playlist_item_id = "entry"
        save_state(state_path, state)
        item.video.unlink()
        if item.folder and item.logs:
            for log in item.logs:
                log.unlink()
            item.folder.rmdir()
        for suffix in (".mov", ".jpg", ".json"):
            pipeline.render_path(cfg, item.output_name).with_suffix(suffix).unlink(missing_ok=True)
        return record

    def pump(self):
        """Join only work that was submitted, then drain its events. No wall-clock polling."""
        for _ in range(30):
            self.station.tick()
            futures = tuple(self.station.working.values())
            if not futures:
                return
            for future in futures:
                future.result(TIMEOUT)
        pytest.fail("Station did not settle")

    def poll(self):
        self.time += 1
        self.pump()

    def ready(self):
        self.station.start()
        self.pump()
        return self.station

    def rendered(self):
        s = self.ready()
        s.start_import()
        self.pump()
        r = s.recordings[0]
        s.prepare_publish(r)
        self.pump()
        return s.get(r.name)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    instance = Rig(tmp_path, monkeypatch)
    yield instance
    instance.station.close()


def test_polling_port_busy_and_unplug(rig):
    rig.busy = True
    s = rig.ready()
    assert s.drone.detail == "Port in use. Close Betaflight Configurator."
    rig.busy = False
    for _ in range(3):
        rig.poll()
    assert rig.probes == ["COM5"]
    rig.poll()
    assert rig.probes == ["COM5", "COM5"]
    assert s.drone.identity == "BTFL" and s.flash_total == 16_000_000
    for _ in range(3):
        rig.poll()
    assert len(rig.probes) == 2
    rig.ports.clear()
    rig.card = None
    rig.poll()
    assert s.drone.lamp == s.card.lamp == "absent"
    assert not s.can_import and import_caption(s, s.plan) == "INSERT THE DVR CARD"


def test_selection_and_exact_erase_plan(rig):
    rig.paths += [rig.clip("PICT2.AVI"), rig.clip("PICT3.AVI")]
    rig.saved.add(rig.paths[-1])
    s = rig.ready()
    assert [c.selected for c in s.clips] == [True, True, False]
    assert import_caption(s, s.plan) == "IMPORT 2 CLIPS + BLACKBOX\nERASE COPIED CLIPS + FLASH"
    s.clips[1].selected = False
    shown = s.plan
    assert import_caption(s, shown) == "IMPORT 1 CLIP + BLACKBOX\nERASE COPIED CLIPS · KEEP FLASH"
    rig.saved.add(rig.paths[1])
    s._card_revision += 1
    rig.poll()
    assert s.plan.erase_flash and not s.start_import(shown)
    assert not rig.imports
    s.erase = False
    assert import_caption(s, s.plan).endswith("KEEP ORIGINALS")
    rig.ports.clear()
    rig.poll()
    assert import_caption(s, s.plan) == "IMPORT 1 CLIP WITHOUT BLACKBOX\nKEEP ORIGINALS"
    s.start_import()
    rig.pump()
    options = rig.imports[0]
    assert options["no_blackbox"] and options["keep"] and options["videos"] == rig.paths[:1]


def test_import_handoff_and_real_jpeg(rig):
    s = rig.ready()
    s.start_import()
    rig.pump()
    assert s.import_job.done and s.card.lamp == s.drone.lamp == "safe"
    r = s.recordings[0]
    assert r.status == "Rendered" and r.image.size == (16, 9)
    assert s.import_job.folders == (r.source.folder,)
    assert [step.name for step in r.render.steps] == ["PREPARE", "FRAMES", "VERIFY", "THUMBNAIL"]


def test_import_failure_retry_with_no_probe_during_import(rig, monkeypatch):
    s = rig.ready()
    entered, release = Event(), Event()

    def fail(cfg, **options):
        options["status"](importer.Device.CARD, importer.Phase.COPYING)
        entered.set()
        assert release.wait(TIMEOUT)
        raise importer.ImportFailure("Card copy disconnected.")

    monkeypatch.setattr(importer, "run_import", fail)
    scans = rig.card_scans
    s.start_import()
    try:
        assert entered.wait(TIMEOUT)
        s.tick()
        assert s.card.lamp == "busy"
        rig.ports[:] = ["COM6"]
        rig.time += 1
        s.tick()
        s.working["poll"].result(TIMEOUT)
        s.tick()
        assert rig.probes == ["COM5"] and rig.card_scans == scans
    finally:
        release.set()
    rig.pump()
    assert s.import_job.error == "Card copy disconnected. Nothing was erased."
    monkeypatch.setattr(importer, "run_import", rig.copy)
    assert s.start_import()
    rig.pump()
    assert s.import_job.done and not s.import_job.error


def test_import_erase_refuses_cancel_before_worker_message_is_drained(rig, monkeypatch):
    s = rig.ready()
    entered, release = Event(), Event()

    def erase(cfg, **options):
        options["status"](importer.Device.CARD, importer.Phase.ERASING)
        entered.set()
        assert release.wait(TIMEOUT)
        return rig.copy(cfg, **options)

    monkeypatch.setattr(importer, "run_import", erase)
    s.start_import()
    try:
        assert entered.wait(TIMEOUT)
        assert not s.request_shutdown()
        assert not s.stop_import()
        assert not s.import_job.cancelled.is_set()
    finally:
        release.set()
    rig.pump()


def test_render_sync_failure_and_stop(rig, monkeypatch):
    s = rig.ready()
    s.auto_render = False
    s.start_import()
    rig.pump()
    r = s.recordings[0]
    monkeypatch.setattr(pipeline, "render_source", lambda *a, **k: (_ for _ in ()).throw(SyncError("Sync failed.")))
    s.start_render([r])
    rig.pump()
    r = s.get(r.name)
    assert r.status == "Failed" and r.sync_failed and s.can_link(r)
    entered, release = Event(), Event()

    def stoppable(cfg, item, digest, *, observer, **opts):
        assert cfg.overlay_style == "off" and not item.logs
        entered.set()
        assert release.wait(TIMEOUT)
        observer.check()
        pytest.fail("Render continued after Stop")

    monkeypatch.setattr(pipeline, "render_source", stoppable)
    r.panels = "Off"
    s.start_render([r])
    s.tick()
    try:
        assert entered.wait(TIMEOUT)
        s.stop_render()
    finally:
        release.set()
    rig.pump()
    assert s.get(r.name).render.error == "Stopped."


def test_link_and_undo(rig, monkeypatch):
    rig.paths += [rig.clip("PICT2.AVI")]
    s = rig.ready()
    s.start_import()
    rig.pump()
    row = s.recordings[0]
    assert s.import_job.folders == (row.folder,) and row.status == "Link logs"
    monkeypatch.setattr(link, "inspect_folder", lambda cfg, folder: (
        [link.VideoInfo(folder / p.name, 75.0) for p in rig.paths],
        [link.LogInfo(1, 1, 12, .5), link.LogInfo(2, 1, 20, .7), link.LogInfo(3, 2, 21, None)],
    ))
    applied = []
    def apply(cfg, folder, mapping):
        applied.append(mapping)
        folders = []
        for name, _ in mapping:
            target = folder.with_name(name.removesuffix(".AVI"))
            target.mkdir()
            (folder / name).rename(target / name)
            folders.append(target)
        (folder / "blackbox.bbl").unlink()
        folder.rmdir()
        return link.LinkResult(folders, cfg.done_dir, [3])

    monkeypatch.setattr(link, "apply_links", apply)
    s.inspect_links(row)
    rig.pump()
    assert s.links.mapping == [("PICT1.AVI", []), ("PICT2.AVI", [])]
    s.links.assign("boot-1", 1)
    s.links.assign("1", 0)
    s.links.undo_assignment()
    s.links.assign("3", 2)
    s.accept_links()
    rig.pump()
    assert applied == [[("PICT1.AVI", [1, 2]), ("PICT2.AVI", [3])]]
    assert s.import_job.folders == tuple(r.source.folder for r in s.recordings)
    assert all(r.status == "Rendered" for r in s.recordings)


def test_resume_after_restart_without_second_upload(rig, monkeypatch):
    r = rig.rendered()
    s = rig.station

    def fail(cfg, item, digest, *, state, state_path, preview, **kwargs):
        rig.uploads.append(("public", preview))
        state.videos[digest] = VideoRecord(item.relative, preview.index, preview.title, "uploaded", None, [], "")
        save_state(state_path, state)
        raise FpvError("Thumbnail rejected.")

    monkeypatch.setattr(pipeline, "publish_source", fail)
    s.start_publish(r)
    rig.pump()
    assert s.get(r.name).pending == "thumbnail"
    s.close()
    rig.station = Station(rig.config, clock=lambda: rig.time)
    s = rig.ready()
    assert s.get(r.name).status == "Resume"
    monkeypatch.setattr(pipeline, "publish_source", rig.publish)
    s.start_publish(s.get(r.name))
    rig.pump()
    assert len(rig.uploads) == 1 and rig.resumes == ["thumbnail"]
    assert s.get(r.name).link == "https://youtu.be/uploaded"


def test_changed_number_keeps_edits_without_sending(rig):
    r = rig.rendered()
    s = rig.station
    r.title, r.description = "My title #25", "My description"
    rig.titles = ["Air75II - Flight #27"]
    s.start_publish(r)
    rig.pump()
    r = s.get(r.name)
    assert not rig.uploads and r.number == 28 and r.review_number == 25
    assert (s.text(r, True), s.text(r, False)) == ("My title #25", "My description")
    assert any("Flight number changed from 25 to 28" in event for event in s.events)


def test_workers_can_run_together_on_different_recordings(rig, monkeypatch):
    publishing = rig.rendered()
    s = rig.station
    (rig.cfg.videos_dir / "PICT9.AVI").write_bytes(b"second recording")
    s.reload()
    rig.pump()
    rendering = s.get("PICT9.AVI")
    s.reset_import()
    s.auto_render = False
    rig.paths.append(rig.clip("PICT2.AVI"))
    rig.poll()
    entered = {name: Event() for name in ("import", "render", "publish")}
    release = Event()

    def held(name, operation):
        def work(*args, **kwargs):
            entered[name].set()
            assert release.wait(TIMEOUT)
            return operation(*args, **kwargs)
        return work

    monkeypatch.setattr(importer, "run_import", held("import", rig.copy))
    monkeypatch.setattr(pipeline, "render_source", held("render", rig.render))
    monkeypatch.setattr(pipeline, "publish_source", held("publish", rig.publish))
    try:
        s.start_publish(publishing)
        s.start_render([publishing, rendering])
        s.start_import()
        s.tick()
        assert all(gate.wait(TIMEOUT) for gate in entered.values())
        assert publishing.status == "Publishing" and rendering.status == "Rendering"
        assert not s.can_import and not s.can_publish(rendering)
    finally:
        release.set()
    rig.pump()
    assert s.get(rendering.name).status == "Rendered"
    assert s.get(publishing.name).status == "Published"


def test_reload_caches_digest_and_reports_bad_folder(rig, monkeypatch):
    from fpv_uploader.state import file_sha256

    video = rig.cfg.videos_dir / "PICT9.AVI"
    video.write_bytes(b"first edit")
    bad = rig.cfg.videos_dir / "broken"
    bad.mkdir()
    (bad / "blackbox.bbl").touch()
    digests = []
    hashing, release = Event(), Event()

    def hash_video(path):
        hashing.set()
        assert release.wait(TIMEOUT)
        digests.append(path)
        return file_sha256(path)

    monkeypatch.setattr("fpv_uploader.tui.station.file_sha256", hash_video)
    s = rig.station
    s.start()
    s.tick()
    try:
        assert hashing.wait(TIMEOUT)
        s.tick()
        for name in ("account", "poll"):
            if future := s.working.get(name):
                future.result(TIMEOUT)
        s.tick()
        assert s.cfg == rig.cfg and s.state.audio_cursor == 0
        assert s.authorized and s.card_root == rig.card and not s.recordings
    finally:
        release.set()
    rig.pump()
    assert s.get(video.name).status == "Ready"
    assert "no video" in s.get(bad.name).problem

    renamed = video.with_name("PICT8.AVI")
    video.rename(renamed)
    revision = s._card_revision
    s.change_config(trim_idle=False)
    rig.poll()
    assert s._card_revision == revision and s.get(renamed.name).status == "Ready"
    assert digests == [video]
    renamed.write_bytes(b"longer second edit")
    s.reload()
    rig.pump()
    assert digests == [video, renamed]


def test_sign_in_enables_preview_and_loads_account_playlists(rig):
    rig.auth = False
    r = rig.rendered()
    s = rig.station
    assert not s.authorized and r.preview is None
    s.account(sign_in=True)
    rig.pump()
    s.prepare_publish(r)
    rig.pump()
    assert s.youtube.identity == "Test Pilot"
    assert s.playlists == {"flights": "Test Flights"}
    assert r.number == 25


def test_config_import_default_applies_to_cli_and_station(rig, monkeypatch):
    keep = []
    monkeypatch.setattr(importer, "run_import", lambda cfg, **options: (
        keep.append(options["keep"]) or importer.ImportResult(cfg.videos_dir, False)))
    s = rig.ready()
    assert s.erase
    s.change_config(import_erase=False, overlay_style="off")
    rig.pump()
    assert not s.erase and s.panels_for() == "Off"
    args = ["import", "--config", str(rig.config)]
    assert cli.main(args) == 0
    s.change_config(import_erase=True)
    rig.pump()
    assert cli.main(args + ["--keep"]) == 0
    assert cli.main(args) == 0
    assert keep == [True, True, False]


def test_cli_opens_the_station(rig, monkeypatch):
    from fpv_uploader.tui import FpvUploaderApp

    launched = []
    monkeypatch.setattr(FpvUploaderApp, "run", lambda app: launched.append(app.config_path))
    assert cli.main(["tui", "--config", str(rig.config)]) == 0
    assert launched == [rig.config]


async def until(pilot, condition):
    async with asyncio.timeout(TIMEOUT):
        while not condition():
            await pilot.pause()


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_pilot_happy_path_and_one_action_publish(rig, monkeypatch, size):
    from textual.widgets import RichLog

    from fpv_uploader.tui import FpvUploaderApp
    from fpv_uploader.tui.app import Confirm

    monkeypatch.setattr("fpv_uploader.tui.app.monotonic", lambda: rig.time)

    async def drive():
        s = rig.station
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=size) as pilot:
            await until(pilot, lambda: s.can_import and not app.query_one("#go").disabled)
            await pilot.press("g")
            await until(pilot, lambda: app.stage == 3 and app.query_one_optional("#title") is not None)
            assert app.publish_record.image.size == (16, 9)
            assert app.query_one("#preview-image").display
            await pilot.press("g")
            assert not isinstance(app.screen, Confirm)
            rig.time += 1
            await pilot.press("g")
            await until(pilot, lambda: s.last_upload is not None)
            assert rig.uploads[0][0] == "public"
            assert s.last_upload.link == "https://youtu.be/uploaded"
            assert not app.publish_records and not app.render_queue
            app.action_log()
            log = app.query_one(RichLog)
            await pilot.pause()
            before = len(log.lines)
            s.add_event("A new job event.")
            await app.redraw()
            assert len(log.lines) == before + 1

    asyncio.run(drive())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_pilot_link_power_cycle_and_confirm_unlinked_clip(rig, monkeypatch, size):
    from fpv_uploader.tui import FpvUploaderApp
    from fpv_uploader.tui.app import Confirm

    rig.paths += [rig.clip("PICT2.AVI")]
    monkeypatch.setattr("fpv_uploader.tui.app.monotonic", lambda: rig.time)
    monkeypatch.setattr(link, "inspect_folder", lambda cfg, folder: (
        [link.VideoInfo(folder / p.name, 75) for p in rig.paths], [link.LogInfo(1, 1, 20, .7)]))
    applied = []
    monkeypatch.setattr(link, "apply_links", lambda cfg, folder, mapping: (
        applied.append(mapping) or link.LinkResult([], cfg.done_dir, [])))

    async def drive():
        s = rig.station
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=size) as pilot:
            await until(pilot, lambda: s.can_import and not app.query_one("#go").disabled)
            await pilot.click("#go", offset=(2, 1))
            await until(pilot, lambda: app.linking and app.query_one_optional("#logs") is not None)
            await pilot.click("#logs", offset=(3, 1))
            await pilot.press("x", "u")
            assert s.links.logs[0].clips == {"PICT1.AVI"}
            await pilot.press("2", "1")
            rig.time += 1
            await pilot.press("g")
            assert isinstance(app.screen, Confirm) and "PICT2.AVI" in app.screen.copy
            await pilot.press("escape")
            assert not applied
            await pilot.press("g")
            await pilot.press("tab", "enter")
            await until(pilot, lambda: bool(applied) and not app.linking)
            assert applied == [[("PICT1.AVI", [1]), ("PICT2.AVI", [])]]

    asyncio.run(drive())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_pilot_quit_during_import_waits_for_worker(rig, monkeypatch, size):
    from fpv_uploader.tui import FpvUploaderApp
    from fpv_uploader.tui.app import Confirm

    entered, release, finished = Event(), Event(), Event()

    def cancellable(cfg, *, cancelled, **options):
        entered.set()
        assert cancelled.wait(TIMEOUT)
        assert release.wait(TIMEOUT)
        finished.set()
        raise FpvError("Import cancelled.")

    monkeypatch.setattr(importer, "run_import", cancellable)

    async def drive():
        s = rig.station
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=size) as pilot:
            await until(pilot, lambda: s.can_import and not app.query_one("#go").disabled)
            await pilot.press("g")
            assert await asyncio.to_thread(entered.wait, TIMEOUT)
            try:
                await pilot.press("ctrl+q")
                assert isinstance(app.screen, Confirm) and app.screen.focused.id == "cancel"
                await pilot.click("#confirm")
                await until(pilot, lambda: s.import_job.cancelled.is_set())
                assert not app._exit and not finished.is_set()
            finally:
                release.set()
            assert await asyncio.to_thread(finished.wait, TIMEOUT)
            await until(pilot, lambda: app._exit)

    asyncio.run(drive())


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_pilot_scope_follows_the_render_and_replays(rig, monkeypatch, size):
    from test_sync_trace import Collect, one_flight

    from fpv_uploader.sync import synchronize
    from fpv_uploader.sync_trace import FlowSample, RefineTrace, SearchTrace, VerifyTrace
    from fpv_uploader.tui import FpvUploaderApp
    from fpv_uploader.tui.scope import SyncReplay, SyncScope

    flight, flow = one_flight()
    traced = Collect()
    synchronize(flow, [[flight]], traced)
    points = np.full((20, 2), 40, np.float32)
    sample = FlowSample(np.tile(np.arange(120, dtype=np.uint8), (96, 1)), points, points + 3, np.ones(20, bool),
                        (0.08, 0.72), 1.0, 1.0, 2.0, 0.5, np.linspace(0, 1, 30), np.ones((3, 30)))
    entered, release = Event(), Event()

    def render(cfg, item, digest, *, observer, **options):
        observer.stage("OPTICAL FLOW")
        observer.sync(sample)
        observer.stage("SYNC LOCK")
        for trace_item in traced.items:
            observer.sync(trace_item)
        observer.stage("FRAMES")
        entered.set()
        assert release.wait(TIMEOUT)
        return rig.render(cfg, item, digest, observer=observer, **options)

    monkeypatch.setattr(pipeline, "render_source", render)

    async def drive():
        s = rig.ready()
        s.auto_render = False
        s.start_import()
        rig.pump()
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=size) as pilot:
            await pilot.press("r")
            app.begin_render([s.recordings[0]])
            await until(pilot, lambda: entered.is_set() and len(app.query(SyncScope)) == 1
                        and len(s.recordings[0].trace.later) == 3)
            scope = app.query_one(SyncScope)
            for kind, seconds in ((SearchTrace, 2.4), (RefineTrace, 3.8), (VerifyTrace, 2.8)):
                await until(pilot, lambda: isinstance(scope.shown[0], kind))
                assert scope.shown[2] == "Replay in slow motion"
                rig.time += seconds
            await until(pilot, lambda: scope.shown[1:3] == (1.0, ""))
            assert s.recordings[0].status == "Rendering" and s.recordings[0].render.step.name == "FRAMES"
            assert scope.strips
            await pilot.press("v")
            assert isinstance(app.screen, SyncReplay)
            replay = app.screen.query_one(SyncScope)
            await until(pilot, lambda: replay.strips and replay.shown[0] is None)
            await pilot.press("right")
            assert isinstance(replay.shown[0], SearchTrace)
            await pilot.press("escape")
            assert not isinstance(app.screen, SyncReplay)
            # Below the minimum size the scope gives its room up, and the checklist stays.
            await pilot.resize_terminal(80, 16)
            await until(pilot, lambda: not app.query_one(SyncScope).strips)
            assert app.query_one("#pipeline").region.height
            release.set()
            # Watching the replay did not cancel the move to Publish.
            await until(pilot, lambda: app.query_one_optional("#publish-layout") is not None)
            assert app.stage == 3 and app.publish_record.status == "Rendered" and not app.query(SyncScope)

    asyncio.run(drive())


def test_only_the_latest_traces_stay_in_memory(rig):
    from fpv_uploader.tui.model import Recording, Status

    records = [Recording(str(i), Status.READY) for i in range(7)]
    for record in records:
        rig.station._sync_item(record, object())
    assert [bool(record.trace) for record in records] == [False, False, True, True, True, True, True]


@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
def test_pilot_one_log_for_two_clips(rig, monkeypatch, size):
    from fpv_uploader.tui import FpvUploaderApp
    from fpv_uploader.tui.widgets import Rows

    rig.paths += [rig.clip("PICT2.AVI")]
    monkeypatch.setattr("fpv_uploader.tui.app.monotonic", lambda: rig.time)
    monkeypatch.setattr(link, "inspect_folder", lambda cfg, folder: (
        [link.VideoInfo(folder / p.name, 75) for p in rig.paths], [link.LogInfo(1, 1, 20, .7)]))
    applied = []
    monkeypatch.setattr(link, "apply_links", lambda cfg, folder, mapping: (
        applied.append(mapping) or link.LinkResult([], cfg.done_dir, [])))

    async def drive():
        s = rig.station
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=size) as pilot:
            await until(pilot, lambda: s.can_import and not app.query_one("#go").disabled)
            await pilot.press("g")
            await until(pilot, lambda: app.linking and app.query_one_optional("#logs") is not None)
            assert s.links.logs[0].clips == set()  # one log and two clips: the user decides
            await pilot.press("down", "b")
            assert s.links.logs[0].clips == {"PICT1.AVI", "PICT2.AVI"}
            assert str(app.query_one("#logs", Rows).get_row_at(1)[3]) == "1+2"
            rig.time += 1
            await pilot.press("g")
            await until(pilot, lambda: bool(applied) and not app.linking)
            assert applied == [[("PICT1.AVI", [1]), ("PICT2.AVI", [1])]]

    asyncio.run(drive())


def test_link_assignments_cycle_through_every_choice():
    from fpv_uploader.tui.model import ALL_CLIPS, Clip, Links, Log

    links = Links(Path("flight"), [Clip(Path("A.AVI"), 0), Clip(Path("B.AVI"), 0)], [Log(1, 1, 20, "70%")])
    seen = []
    for _ in range(4):
        links.assign("1", None)
        seen.append(set(links.logs[0].clips))
    assert seen == [{"A.AVI"}, {"B.AVI"}, {"A.AVI", "B.AVI"}, set()]
    links.assign("boot-1", ALL_CLIPS)
    assert links.mapping == [("A.AVI", [1]), ("B.AVI", [1])]
    links.assign("1", 2)  # a digit means that clip only
    assert links.mapping == [("A.AVI", []), ("B.AVI", [1])]
    links.undo_assignment()
    assert links.mapping == [("A.AVI", [1]), ("B.AVI", [1])]
    links.assign("1", 0)
    assert links.mapping == [("A.AVI", []), ("B.AVI", [])]


def test_trace_thins_pictures_and_keeps_all_motion():
    from fpv_uploader.sync_trace import FlowSample
    from fpv_uploader.tui.model import KEPT_PICTURES, SyncTrace

    trace = SyncTrace()
    for i in range(180):
        trace.add(FlowSample(*[None] * 5, float(i), 0.0, 0.0, 0.0, np.array([i]), np.zeros((3, 1))), 0.0)
    trace.add(object(), 1.0)
    assert len(trace.samples) == KEPT_PICTURES and [trace.samples[0].time, trace.samples[-1].time] == [0, 179]
    assert len(trace.times) == 180 and trace.rates.shape == (3, 180) and len(trace.later) == 1


def test_old_uploads_without_a_thumbnail_are_published(rig):
    records = {"old": VideoRecord("old/PICT1.AVI", 25, "Flight #25", "a", "entry", [], ""),
               "cut": VideoRecord("cut/PICT1.AVI", 26, "Flight #26", "b", None, [], "")}
    save_state(rig.cfg.state_file, State(audio_cursor=0, videos=records))
    rig.station.start()
    rig.pump()
    assert {r.name: r.status for r in rig.station.recordings} == {
        "old/PICT1.AVI": "Published", "cut/PICT1.AVI": "Problem"}


def test_auto_single_flight_and_rearm_without_publishing_backlog(rig):
    other = rig.cfg.videos_dir / "previous.avi"
    other.write_bytes(b"old flight")
    s = rig.ready()
    s.start_render(s.recordings)
    rig.pump()
    s.erase = s.download = s.auto_render = False
    s.set_auto(True)
    rig.pump()
    assert len(rig.imports) == len(rig.uploads) == 1
    assert not any(rig.imports[0][key] for key in ("keep", "keep_flash", "no_blackbox"))
    assert rig.renders[-1][1].logs and s.get(other.name).status == "Rendered"
    assert s.auto and s.import_job is None and not s.batch
    rig.poll()
    assert len(rig.imports) == 1
    rig.paths = [rig.clip("PICT3.AVI")]
    rig.poll()
    assert len(rig.imports) == len(rig.uploads) == 2


def test_auto_waits_for_exactly_one_new_clip_flash_and_youtube(rig):
    rig.paths.append(rig.clip("PICT2.AVI"))
    s = rig.ready()
    s.clips[-1].selected = False
    s.set_auto(True)
    rig.pump()
    assert not rig.imports
    rig.paths.pop()
    s.flash = 0
    rig.poll()
    assert not rig.imports
    s.flash = 10
    s.youtube.lamp = "attention"
    rig.poll()
    assert not rig.imports
    s.set_auto(False)
    s.youtube.lamp = "ready"
    rig.poll()
    assert not rig.imports


def test_auto_disarms_after_sync_error(rig, monkeypatch):
    def fail(*args, **kwargs):
        raise SyncError("Failed to sync")

    monkeypatch.setattr(pipeline, "render_source", fail)
    s = rig.ready()
    s.set_auto(True)
    rig.pump()
    rig.poll()
    assert not s.auto and s.flow_error == "Failed to sync"
    assert len(rig.imports) == 1 and not rig.uploads


def test_publish_batch_refreshes_number_and_stops_on_failure(rig, monkeypatch):
    for i in range(3):
        (rig.cfg.videos_dir / f"clip{i}.avi").write_bytes(bytes([i]))
    s = rig.ready()
    s.start_render(s.recordings)
    rig.pump()
    for r in s.recordings:
        s.prepare_publish(r)
        rig.pump()
    s.recordings[1].visibility = "Private"

    def publish(*args, **kwargs):
        if len(rig.uploads) == 2:
            raise FpvError("offline")
        return rig.publish(*args, **kwargs)

    monkeypatch.setattr(pipeline, "publish_source", publish)
    s.start_batch(s.recordings)
    rig.pump()
    assert [(privacy, preview.index) for privacy, preview in rig.uploads] == [("public", 25), ("private", 26)]
    assert not s.batch and "offline" in s.flow_error
    assert s.get("clip2.avi").status == "Rendered"


def test_real_import_icons_and_auto_button(rig):
    from fpv_uploader.tui import FpvUploaderApp

    async def drive():
        s = rig.ready()
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=(80, 24)) as pilot:
            for width in (80, 184):
                await pilot.resize_terminal(width, 24)
                await pilot.pause()
                card, drone = app.query(".icon")
                assert (card.region.center[0] + drone.region.center[0]) / 2 == width / 2
                assert not app.query("#stage-4")
            await pilot.click("#auto")
            await until(pilot, lambda: s.last_upload is not None and app.stage == 1)
            assert s.auto and s.import_job is None
            await pilot.click("#auto")
            assert not s.auto

    asyncio.run(drive())


def test_pilot_three_ready_videos_one_click(rig):
    from fpv_uploader.tui import FpvUploaderApp

    async def drive():
        for i in range(3):
            (rig.cfg.videos_dir / f"clip{i}.avi").write_bytes(bytes([i]))
        s = rig.ready()
        s.start_render(s.recordings)
        rig.pump()
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("p")
            await until(pilot, lambda: "PUBLISH 3 VIDEOS" in app.query_one("#go").label.plain)
            await pilot.click("#go")
            await until(pilot, lambda: not s.batch and len(rig.uploads) == 3)
            assert [r.index for _, r in rig.uploads] == [25, 26, 27]
            assert not app.publish_records

    asyncio.run(drive())


def test_settings_are_saved_in_their_stages(rig):
    from textual.widgets import Select

    from fpv_uploader.tui import FpvUploaderApp

    async def drive():
        s = rig.ready()
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#default-erase")
            await until(pilot, lambda: not s.cfg.import_erase)
            await pilot.press("r")
            await pilot.click("#default-trim")
            await until(pilot, lambda: not s.cfg.trim_idle)
            app.query_one("#default-panels", Select).value = "Classic"
            await until(pilot, lambda: s.cfg.overlay_style == "current")
            await pilot.press("i")
            assert app.stage == 1
            await pilot.press("p")
            app.query_one("#default-playlist", Select).value = ""
            await until(pilot, lambda: not s.cfg.playlist_id)
            app.query_one("#default-playlist", Select).value = "flights"
            await until(pilot, lambda: s.cfg.playlist_id == "flights")
            assert not s.erase

    asyncio.run(drive())


def test_same_filename_distinguishes_import_times_and_linked_clips():
    from fpv_uploader.tui.model import Recording, Status

    def name(folder):
        return Recording(folder + "/PICT0001.AVI", Status.READY).display_name

    assert name("flight_2026-12-24_164312_1") == "26-12-24 16:43:12·1"
    assert name("flight_2026-12-24_164312_2") != name("flight_2026-12-24_164312_1")
    assert name("flight_2026-12-24_164312") != name("flight_2026-12-24_164313")


def test_auto_shows_live_render_and_disarming_keeps_it_local(rig, monkeypatch):
    from fpv_uploader.tui import FpvUploaderApp
    from fpv_uploader.tui.preview import PreviewFrame, RenderPreview, Telemetry

    entered, release = Event(), Event()

    def render(cfg, item, digest, *, observer, **options):
        observer.stage("FRAMES")
        observer.progress(10, 100)
        frame = PreviewFrame(Image.new("RGB", (320, 240), "#287881"), 12, 10, Telemetry(amps=7))
        observer.station._events.put((observer._show_preview, (frame,)))
        entered.set()
        assert release.wait(TIMEOUT)
        return rig.render(cfg, item, digest, observer=observer, **options)

    monkeypatch.setattr(pipeline, "render_source", render)

    async def drive():
        s = rig.ready()
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            try:
                await until(pilot, lambda: entered.is_set() and app.query_one_optional(RenderPreview) is not None)
                await until(pilot, lambda: "7.0 A" in app.query_one(RenderPreview).shown.plain)
                assert app.stage == 2 and app.query_one(RenderPreview).size.height >= 9
                await pilot.press("a")
                assert not s.auto
            finally:
                release.set()
            await until(pilot, lambda: app.render_target is not None)
            assert not s.batch and not rig.uploads

    asyncio.run(drive())


def test_auto_does_not_publish_a_render_without_telemetry(rig):
    s = rig.ready()
    s.set_auto(True)
    s.tick()
    assert s.auto_job
    s.change_config(overlay_style="off")
    rig.pump()
    assert not s.auto and "without telemetry" in s.flow_error
    assert len(rig.renders) == 1 and not rig.uploads


def test_template_change_keeps_the_number_of_edited_text(rig):
    r = rig.rendered()
    s = rig.station
    r.title = "Dive #25"
    s.change_config(title_template="Dive #{n}")
    rig.pump()
    assert r.preview is None and r.review_number == 25
    rig.titles = ["Dive #27"]
    s.start_batch([r])
    rig.pump()
    assert not rig.uploads and r.number == 28 and "Flight number changed" in s.flow_error
    rig.titles = []
    r.drop_preview()
    s.prepare_publish(r)
    rig.pump()
    assert r.number == 25 and r.review_number is None


def test_stop_dialog_also_stops_the_next_auto_step(rig, monkeypatch):
    from fpv_uploader.tui import FpvUploaderApp

    rendering, finish_render = Event(), Event()

    def render(*args, **kwargs):
        rendering.set()
        assert finish_render.wait(TIMEOUT)
        return rig.render(*args, **kwargs)

    monkeypatch.setattr(pipeline, "render_source", render)

    async def drive():
        s = rig.ready()
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=(120, 36)) as pilot:
            try:
                await pilot.click("#auto")
                await until(pilot, lambda: rendering.is_set() and app.query_one_optional("#stop-render") is not None)
                await pilot.press("escape")
                assert app.screen.heading == "STOP RENDER"
                finish_render.set()
                await until(pilot, lambda: app.render_target is not None)
                assert not s.batch and not rig.uploads
                await pilot.click("#confirm")
                await until(pilot, lambda: not s.auto)
            finally:
                finish_render.set()
            await until(pilot, lambda: s.active("Publishing") is None)
            assert s.last_upload is None and not s.batch

    asyncio.run(drive())


def test_failed_import_leaves_auto_available(rig, monkeypatch):
    from fpv_uploader.tui import FpvUploaderApp

    def fail(cfg, **options):
        raise importer.ImportFailure("Card copy disconnected.")

    monkeypatch.setattr(importer, "run_import", fail)

    async def drive():
        s = rig.ready()
        app = FpvUploaderApp(rig.config, station=s)
        async with app.run_test(size=(80, 24)) as pilot:
            app.begin_import(s.plan)
            await until(pilot, lambda: s.import_job.done and not app.follow_import)
            assert app.can_toggle_auto()

    asyncio.run(drive())
