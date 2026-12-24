"""Walk the mock with Pilot and save reviewable terminal snapshots without station I/O."""

from argparse import ArgumentParser
import asyncio
from pathlib import Path
import sys
from tempfile import mkdtemp
from time import monotonic
from unittest.mock import patch

from textual.widgets import Button, Input

from app import Confirm, StationApp
from fake import JOB_TIME_SCALE, SCENARIOS
from model import Log, SYNC_SCENE_SECONDS
from scope import CAPTIONS, SCENES, SyncReplay, SyncScope
from widgets import GREEN, Rows

SIZES = ((120, 36), (80, 24))
SPEED = 9


class Walk:
    def __init__(self, app, pilot, folder, size):
        self.app, self.pilot, self.folder, self.size = app, pilot, folder, size

    @property
    def station(self):
        return self.app.station

    async def until(self, condition, description, timeout=5):
        deadline = monotonic() + timeout
        while not condition():
            assert monotonic() < deadline, description
            await self.pilot.pause(.025)
        await self.pilot.pause()

    async def click(self, selector):
        widget = self.app.screen.query_one(selector) if isinstance(selector, str) else selector
        await self.pilot.click(widget, offset=(min(2, widget.region.width - 1), widget.region.height // 2))
        await self.pilot.pause()

    def render_has(self, text):
        return any(text in str(widget.render()) for widget in self.app.query("#render-body Static"))

    def save(self, name):
        go = self.app.query_one("#go", Button)
        assert self.app.size.region.contains_region(go.region), (name, go.region, self.app.size)
        assert len(go.label.plain) + 4 <= go.region.width, (name, go.label, go.region)
        for table in self.app.query(Rows):
            assert not table.show_horizontal_scrollbar, (name, table.id)
            assert table.virtual_size.width <= table.content_region.width, (
                name, table.id, table.virtual_size, table.content_region)
        width, height = self.size
        self.app.save_screenshot(f"{width}x{height}-{self.station.scenario}-{name}.svg", str(self.folder))


async def happy(walk):
    p, app, s = walk.pilot, walk.app, walk.station
    walk.save("watch")
    await walk.until(lambda: s.card.lamp == "ready", "Card did not arrive")
    walk.save("import")
    await p.press("g")
    j = s.import_job
    await walk.until(lambda: j.lanes[0].verified, "Card did not verify")
    assert j.erase and j.lanes[0].phase == "Verified. Waiting for the drone before erasing"
    assert not j.lanes[1].verified and s.card.lamp == "busy" and s.clips and s.flash
    walk.save("erase-wait")
    while not j.done:
        if any(lane.phase == "Erase" for lane in j.lanes):
            assert all(lane.verified for lane in j.lanes)
        await p.pause(.025)
    assert not s.clips and not s.flash
    await walk.until(lambda: app.query("#auto-progress"), "Import result did not appear")
    walk.save("safe")
    assert s.import_job.lanes[1].verified and len(s.recordings[0].logs) == 10
    assert app.stage == 1 and app.query_one("#auto-progress").display
    assert app.query_one("#stage-1", Button).label.plain.endswith("done")
    assert "GO TO RENDER" in app.query_one("#go", Button).label.plain
    lanes = app.query_one("#lanes")
    assert lanes.region.height == 9 and app.query_one("#view").content_region.contains_region(lanes.region)
    assert lanes.render().plain.count("AVG") == 2 and "ETA" not in lanes.render().plain
    await walk.until(lambda: app.stage == 3, "Auto-render did not open Publish")
    assert app.publish_record is s.recordings[0] and s.recordings[0].status == "Rendered"
    viewport = app.query_one("#view").content_region
    description = app.query_one("#description")
    thumbnail = app.query_one("#preview-image")
    assert description.region.height >= 3 and viewport.contains_region(description.region)
    if walk.size[0] >= 120:
        rows = thumbnail.render().plain.splitlines()
        assert len(rows) >= 14 and len(rows[0]) >= 48 and viewport.contains_region(thumbnail.region)
    elif walk.size[0] < 100:
        assert not thumbnail.display
        assert viewport.contains_region(app.query_one("#templates").region)
    walk.save("publish")
    await asyncio.sleep(max(0, app.go_guard - monotonic()))
    await p.press("g")
    assert isinstance(app.screen, Confirm) and app.screen.focused.id == "confirm"
    walk.save("confirm-public")
    await p.press("enter")
    walk.save("upload")
    await walk.until(lambda: s.recordings[0].status == "Published", "Publish did not finish")
    walk.save("live")
    assert s.recordings[0].link.endswith("0090")
    await p.press("2")
    assert app.render_record is None
    table = app.query_one("#recordings", Rows)
    assert [name for name, _ in table.cells] == ["done", "PICT0007.AVI"]
    assert table.cells[-1][1][0] == "" and table.cells[-1][1][-1] == "Published #90"
    assert not table.show_cursor
    assert app.query_one("#go", Button).label.plain == "g  GO TO IMPORT"
    assert walk.render_has("Nothing to render.")
    assert walk.render_has("Import a flight to start.")
    walk.save("render-after-publish")
    await p.click("#recordings", offset=(6, 2))
    await walk.until(lambda: app.render_record is s.recordings[0], "Could not select the Published row")
    assert walk.render_has("RENDER REPORT")
    assert not app.query_one_optional("#readout") and not app.query_one_optional(SyncScope)
    timeline = app.query_one("#timeline").render().plain
    expected = "kept 6:42 · trimmed 1:05" if app.trace is not None else "kept 5:55 · trimmed 0:57"
    assert timeline.startswith("FLIGHT TIMELINE  " + expected)
    assert "█ kept  · trimmed  1-6 chapters" in timeline and "│" not in timeline
    if app.trace is not None:
        assert app.query_one("#replay", Button).label.plain == "v  Replay sync"
    walk.save("render-report")


async def multi(walk):
    p, app, s = walk.pilot, walk.app, walk.station
    assert [clip.selected for clip in s.clips] == [True, True, False]
    await p.click("#clips", offset=(2, 2))
    assert not s.clips[1].selected
    await p.click("#clips", offset=(2, 2))
    assert s.clips[1].selected
    await walk.click("#erase")
    await p.click("SelectOverlay", offset=(4, 1))
    await walk.until(lambda: not s.erase, "Erase policy did not change")
    walk.save("keep")
    await walk.click("#go")
    j = s.import_job
    await walk.until(lambda: s.card.lamp == "safe", "Card did not verify")
    assert s.drone.lamp == "busy"
    walk.save("card-safe")
    await walk.until(lambda: j.done, "Import did not finish")
    assert len(s.clips) == 3 and s.flash
    await walk.until(lambda: app.stage == 2 and app.linking, "Import did not open Link logs")
    assert monotonic() < app.go_guard
    await p.press("g")
    assert app.linking and s.suggested
    walk.save("suggested")
    await p.click("#logs", offset=(3, 2))
    assert s.link_logs[0].clip == s.link_clips[1].name
    await p.press("1", "2")
    assert app.stage == 2 and app.linking and s.link_logs[0].clip == s.link_clips[1].name
    await p.press("x", "u")
    assert s.link_logs[0].clip == s.link_clips[1].name
    await p.click("#logs", offset=(3, 1))
    await p.press("1")
    assert all(log.clip == s.link_clips[0].name for log in s.link_logs if log.boot == 1)
    await p.click("#logs", offset=(3, 2))
    await p.click("#logs", offset=(3, 2))
    assert not s.link_logs[0].clip
    walk.save("assigned")
    await walk.click("#go")
    assert not app.linking and len(s.pending_logs) == 1
    await walk.click("#stage-4")
    walk.save("setup")
    await walk.click("#stage-3")
    assert app.stage == 3 and app.publish_record is not None
    walk.save("ready-to-publish")


async def other(walk, name):
    p, app, s = walk.pilot, walk.app, walk.station
    walk.save("initial")
    if name == "empty":
        assert s.drone.lamp == s.card.lamp == "absent"
        assert app.query_one("#go", Button).disabled and not any(s.plan)
        await p.press("2")
        assert app.render_record is None and not app.query_one_optional(Rows)
        assert app.query_one("#go", Button).label.plain == "g  GO TO IMPORT"
        assert walk.render_has("Nothing to render.")
        walk.save("render-empty")
        await p.press("g")
        assert app.stage == 1
        await walk.click("#add-disk")
        assert len(s.available_clips) == 1 and s.available_clips[0].disk
        await p.press("ctrl+p", *"multi")
        await p.press("down", "enter")
        await walk.until(lambda: app.station.scenario == "multi", "Palette did not change scenario")
        assert len(app.station.clips) == 3
    elif name == "port-busy":
        assert s.drone.lamp == "attention"
        assert app.query_one("#go", Button).label.plain == "g  IMPORT 1 CLIP, NO BLACKBOX, THEN ERASE"
        details = [widget.render().plain for widget in app.query("#import-layout .right Static")]
        assert any("Port in use" in detail for detail in details)
        assert all("No blackbox data available" not in detail for detail in details)
        await walk.until(lambda: s.drone.lamp == "ready", "Port did not clear")
        walk.save("port-cleared")
    elif name == "auth-expired":
        await p.press("3")
        assert "SIGN IN" in app.query_one("#go", Button).label.plain
        walk.save("sign-in")
        await walk.click("#authorize")
        await p.press("tab")
        assert isinstance(app.focused, Input) and app.focused.id == "title", app.focused
        title = app.focused.value
        await p.press("end", "g", "l", "t", "o", "1", "4")
        assert app.focused.value == title + "glto14"
        assert app.stage == 3 and not app.log_open and app.publish_record.status == "Rendered"
        walk.save("edited-title")
        await p.press("escape")
        assert not isinstance(app.focused, Input)
        await walk.click("#reset-title")
        assert app.publish_record.title is None
        await p.press("l")
        assert app.log_open
        walk.save("log")
        await p.press("l")
        await walk.click("#visibility")
        await p.click("SelectOverlay", offset=(4, 1))
        assert app.publish_record.visibility == "Unlisted"
        await p.press("t")
        walk.save("templates")
        await p.press("end", "left_curly_bracket", "z", "right_curly_bracket")
        assert app.screen.query_one("#save", Button).disabled
        walk.save("invalid-template")
        await p.press("backspace", "backspace", "backspace")
        await walk.click("#chip-n")
        assert not app.screen.query_one("#save", Button).disabled
        await walk.click("#save")
        assert s.templates.title.endswith("{n}{n}")
        await p.press("g")
        assert not isinstance(app.screen, Confirm)
        await walk.click("#pause-publish")
        assert app.publish_record.publish and app.publish_record.status == "Rendered"
        walk.save("resume")
        await p.press("g")
        await walk.until(lambda: app.publish_record.status == "Published", "Publish did not resume")
    else:
        await p.press("g")
        if name == "unplugged":
            await walk.until(lambda: s.import_job.lanes[0].failed, "Card did not disconnect")
            assert not s.import_job.lanes[0].amount
            failed_lane = app.query_one("#lanes").render().plain.split("\n\n")[0]
            assert "ETA" not in failed_lane and "MB/s" not in failed_lane and "KB/s" not in failed_lane
            walk.save("card-disconnected")
        await walk.until(lambda: s.import_job.done, f"{name} import did not finish")
        walk.save("import-result")
        if name == "unplugged":
            assert s.import_job.lanes[1].verified and len(s.saved_logs) == 10
            assert s.flash and not s.clips[0].imported
            await p.press("g")
            await walk.until(lambda: s.import_job.done and s.clips[0].imported, "Card retry failed")
            await p.press("4", "1")
            await walk.until(lambda: s.recordings[0].status == "Rendered", "Retry render did not finish")
            assert app.stage == 1 and "1 ready" in app.query_one("#stage-3", Button).label.plain
        if name == "drone-only":
            assert not s.recordings and len(s.pending_logs) == 10
            await walk.click("#new-import")
            await walk.click("#add-disk")
            await p.press("g")
            await walk.until(lambda: s.import_job.done and s.recordings, "Disk clip did not import")
            assert len(s.recordings[0].logs) == len(s.saved_logs) == 10
            assert all(lane.name != "DRONE" for lane in s.import_job.lanes)
            await p.press("2")
            await walk.until(lambda: app.query_one_optional("#frame-image"), "Frame preview did not open")
            report = [step.result for step in s.recordings[0].render.steps]
            assert report[1:3] == ["4202 frames", "Verified"] and report[4].endswith(" fps")
            viewport = app.query_one("#view").content_region
            frame = app.query_one("#frame-image")
            assert frame.region.height >= 3 and viewport.contains_region(frame.region)
            assert viewport.contains_region(app.query_one("#timeline").region)
            assert "│" in app.query_one("#timeline").render().plain
            walk.save("frames")
            await walk.until(lambda: s.recordings[0].status == "Rendered", "Render did not finish")
            assert app.stage == 2 and "1 ready" in app.query_one("#stage-3", Button).label.plain
            assert app.render_record is None
            assert app.query_one("#go", Button).label.plain == "g  GO TO PUBLISH"
            assert walk.render_has("Disk-01.AVI is ready to publish.")
            walk.save("render-ready-to-publish")
        if name == "sync-fail":
            await p.press("g")
            if app.trace is not None:
                await walk.until(lambda: (scope := app.query_one_optional(SyncScope)) and scope.scene == 0,
                                 "Failed render skipped Optical Flow")
                assert "Simulated failure" in app.query_one(SyncScope).render().plain
                walk.save("failed-flow")
            await walk.until(lambda: s.recordings[0].status == "Failed", "Unexpected render outcome")
            if app.trace is not None:
                scope = app.query_one(SyncScope)
                assert scope.scene == 1 and scope.simulated and scope.progress == 1
                assert "Ratio 1.12, needs 1.30" in scope.render().plain and "Simulated failure" in scope.render().plain
                assert app.query_one("#view").content_region.contains_region(scope.region)
            walk.save("failed")
            assert not app.publish_records
            await walk.click("#plain")
            await walk.until(lambda: s.recordings[0].status == "Rendered", "Plain render failed")
        if name == "card-only":
            with patch("app.monotonic", return_value=10.0) as clock:
                await walk.until(lambda: app.stage == 3, "Plain auto-render did not open Publish")
                assert [step.name for step in s.recordings[0].render.steps] == ["SOUNDTRACK", "COPY", "VERIFY"]
                clock.return_value = 10.599
                await p.press("g")
                assert not isinstance(app.screen, Confirm) and s.recordings[0].status == "Rendered"
                clock.return_value = 10.6
                await p.press("g")
                assert isinstance(app.screen, Confirm)
            walk.save("confirm-after-guard")


def start_recording(app):
    app.tick_timer.pause()
    r = app.station.record(app.station.flight_clip(imported=True))
    r.logs = [Log(1, 1, 1, "")]
    app.station.start_render([r])
    r.status = "Rendering"
    r.render.index = 1
    return r


async def scope_walk(folder, size):
    """Set exact job progress for screenshots that must survive a fast Pilot run."""

    app = StationApp("empty")
    if app.trace is None:
        print(f"{size[0]}x{size[1]} scope scenes require capture_sync.py", flush=True)
        return
    async with app.run_test(size=size) as pilot:
        walk = Walk(app, pilot, folder, size)
        r = start_recording(app)

        async def progress(step, seconds):
            r.render.index, r.render.elapsed = step, seconds * JOB_TIME_SCALE
            await app.redraw()
            await pilot.pause()

        async def view(scene, name, test):
            scope = app.query_one(SyncScope)
            assert scope.scene == scene and CAPTIONS[scene] in scope.render().plain
            assert test in scope.render().plain, (test, scope.render().plain)
            assert app.query_one("#view").content_region.contains_region(scope.region)
            assert len(scope.render().plain.splitlines()) <= scope.content_size.height
            assert all(len(line) <= scope.content_size.width for line in scope.render().plain.splitlines())
            walk.save(name)
            return scope

        await pilot.press("2")
        await progress(1, 3)
        scope = await view(0, "optical-flow", "Video inliers")
        assert all(axis in scope.render().plain for axis in ("ROLL", "PITCH", "YAW"))
        assert "▀" in scope.render().plain
        assert r.clip.seconds == float(app.trace["video_end"])
        assert r.render.steps[1].result == f"{int(app.trace['frame_count']):,} frames"
        assert r.render.steps[4].result.endswith(" fps")
        assert f"{int(app.trace['log_count'])} logs" in app.query_one("#pipeline").render().plain
        await progress(2, 1)
        await view(1, "search-partial", "drift rates scored")
        await progress(2, 2.3)
        await view(1, "search", f"Ratio {float(app.trace['ratio']):.2f}, needs 1.30")
        await pilot.press("4")
        await progress(2, 3.8)
        assert not app.query_one_optional(SyncScope)
        await pilot.press("2")
        scope = await view(2, "refine-late-tab", "Verification sweep")
        assert "Shift score" in scope.render().plain and 0 < scope.progress < .45
        await progress(2, 6.1)
        scope = await view(2, "refine", "Overlap")
        assert "ROLL  r 0.41" in scope.render().plain and "YAW  r 0.91" in scope.render().plain
        await progress(2, 7.2)
        await view(3, "verify-partial", "windows checked")
        await progress(2, 7.8)
        await view(3, "verify", f"{int(app.trace['windows'])} windows agree")
        await progress(2, 8.5)
        scope = await view(3, "lock", "\n" + "SYNC LOCK".center(scope.content_size.width))
        assert scope.render().plain.count("●") == int(app.trace["windows"])
        assert any(segment.style.color.get_truecolor().hex.upper() == GREEN
                   for segment in scope.render_line(1) if "SYNC LOCK" in segment.text)
        app.animation_level = "none"
        await progress(2, 6.3)
        scope = await view(3, "verify-no-animation", "sd ")
        assert "SYNC LOCK" not in scope.render().plain
        assert sum(SYNC_SCENE_SECONDS[1:]) == r.render.step.seconds / JOB_TIME_SCALE

        r.render.index = len(r.render.steps)
        r.status = "Rendered"
        await app.redraw()
        await pilot.pause()
        await pilot.click("#recordings", offset=(6, 2))
        await pilot.press("v")
        assert isinstance(app.screen, SyncReplay)
        replay = app.screen
        assert replay.query_one(SyncScope).render().plain.startswith(SCENES[0])
        await pilot.press("right", "right", "space")
        assert replay.scene == 2 and replay.paused
        assert replay.query_one(SyncScope).render().plain.startswith(SCENES[2])
        walk.save("replay-paused")
        await pilot.press("left")
        assert replay.scene == 1 and replay.paused
        await pilot.press("space")
        assert not replay.paused
        await pilot.press("escape")
        assert not isinstance(app.screen, SyncReplay) and app.render_record is r
    print(f"{size[0]}x{size[1]} animated scope and replay passed", flush=True)


async def missing_trace(folder, size):
    with patch("scope.TRACE_PATH", folder / "missing-sync-trace.npz"):
        app = StationApp("empty")
    async with app.run_test(size=size) as pilot:
        walk = Walk(app, pilot, folder, size)
        start_recording(app)
        await pilot.press("2")
        assert app.trace is None and not app.query_one_optional(SyncScope)
        assert app.query_one("#pipeline") and walk.render_has("Run capture_sync.py to see the sync scope")
        walk.save("missing-trace")
    print(f"{size[0]}x{size[1]} missing trace passed", flush=True)


async def run_pair(folder, size, name):
    app = StationApp(name, speed=SPEED)
    app.animation_level = "none"
    async with app.run_test(size=size) as pilot:
        walk = Walk(app, pilot, folder, size)
        if name == "happy":
            await happy(walk)
        elif name == "multi":
            await multi(walk)
        else:
            await other(walk, name)
    if name == "happy":
        await scope_walk(folder, size)
        await missing_trace(folder, size)
    print(f"{size[0]}x{size[1]} {name} passed", flush=True)


async def teardown():
    for i in range(20):
        # The devices arrive near the first timer tick and mount a fresh Import view.
        app = StationApp(speed=15)
        async with app.run_test(size=SIZES[i % len(SIZES)]) as pilot:
            await asyncio.sleep(.10 + .01 * (i % 5))
            await pilot.press("ctrl+q")
            assert app._exit
    print("20 open/quit cycles passed", flush=True)


async def run(folder):
    start = monotonic()
    slots = asyncio.Semaphore(6)

    async def subprocess(size, name):
        async with slots:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-B", __file__, str(folder), "--size", size, "--scenario", name)
            return (size, name) if await process.wait() else None

    results = await asyncio.gather(teardown(), *(
        subprocess(f"{width}x{height}", name) for width, height in SIZES for name in SCENARIOS
    ))
    if failures := [result for result in results if result]:
        raise SystemExit(f"Failed pairs: {failures}")
    print(f"Walkthrough passed in {monotonic() - start:.1f} seconds. Screenshots in {folder}")


if __name__ == "__main__":
    parser = ArgumentParser(description="Review the ground station in both supported terminal sizes")
    parser.add_argument("outdir", type=Path, nargs="?")
    parser.add_argument("--size", metavar="WxH")
    parser.add_argument("--scenario", choices=SCENARIOS)
    args = parser.parse_args()
    if bool(args.size) != bool(args.scenario):
        parser.error("--size and --scenario must be given together")
    if args.size:
        try:
            width, height = (int(value) for value in args.size.split("x"))
            if min(width, height) < 1:
                raise ValueError
        except ValueError:
            parser.error("--size must be WIDTHxHEIGHT with positive integers")
    folder = args.outdir or Path(mkdtemp(prefix="fpv-tui-"))
    folder.mkdir(parents=True, exist_ok=True)
    if args.size:
        asyncio.run(run_pair(folder, (width, height), args.scenario))
    else:
        asyncio.run(run(folder))
