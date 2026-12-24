"""Simulate station operations in memory so the views can use normal job and device state."""

from dataclasses import replace
from datetime import datetime
from time import monotonic

from model import SYNC_SCENE_SECONDS, Clip, Device, Import, Job, Lane, Log, Recording, Step, Templates, duration

SCENARIOS = ("happy", "multi", "card-only", "drone-only", "empty",
             "port-busy", "unplugged", "sync-fail", "auth-expired")
PLAYLISTS = ("FPV flights", "Practice packs", "None")
VISIBILITIES = ("Public", "Unlisted", "Private")
PANELS = ("OSD", "Classic", "Off")
TRACKS = ("North Loop", "After the Rain", "Open Field", "Last Light", "Blue Hour", "Coast Run")
JOB_TIME_SCALE = 12
TRACE_CLIP = "PICT0007.AVI"


class Station:
    def __init__(self, scenario="happy", speed=1, trace=None):
        self.scenario, self.speed = scenario, speed
        self.trace = trace
        self.clock, self.age = monotonic(), 0.0
        self.events = []
        self.drone, self.card, self.youtube = map(Device, ("DRONE", "SD CARD", "YOUTUBE"))
        self.has_drone = scenario not in ("card-only", "empty")
        self.has_card = scenario not in ("drone-only", "empty")
        self.present = scenario != "happy"
        self.card_back = 0
        self.unplug_once = scenario == "unplugged"
        multi = scenario == "multi"
        self.flash = 12.2 if self.has_drone else 0
        self.flash_saved = False
        self.flash_logs = [
            Log(i, (i - 1) // 3 + 1 if multi else 1, 25 + i * 2,
                ("▁▂▅▇▅▃▁", "▁▅▃▇▇▅▂", "▁▃▇▅▃▅▁")[i % 3])
            for i in range(1, (10 if multi else 11) if self.has_drone else 1)
        ]
        self.clips = [self.flight_clip()] if self.has_card else []
        if multi:
            self.clips += [Clip("PICT0008.AVI", 244, 356), Clip("PICT0006.AVI", 720, 976, True, False)]
        self.download, self.erase, self.auto_render = True, True, True
        self.default_erase, self.panels, self.trim = True, "OSD", True
        self.visibility, self.playlist = "Public", PLAYLISTS[0]
        self.folders = {"Clips folder": "Flight clips", "Renders folder": "Rendered flights"}
        self.authorized, self.music_new = scenario != "auth-expired", 3
        self.auth_days = 5 if self.authorized else 0
        self.templates = Templates("Air75II - Flight #{n}", "Music\n{tracklist}\n\n{chapters}")
        self.next_number, self.track_pick = 90, 0
        self.recordings: list[Recording] = []
        if multi or scenario == "auth-expired":
            prior = self.record(Clip("PICT0006.AVI", 298, 464, True, False))
            prior.render = self.render_job(prior)
            prior.render.index = len(prior.render.steps)
            prior.status, prior.selected = "Rendered", False
        self.import_job: Import | None = None
        self.pending_logs: list[Log] = []
        self.saved_logs: list[Log] = []
        self.link_clips: list[Recording] = []
        self.link_logs: list[Log] = []
        self.link_undo: list[list[str]] = []
        self.suggested = False
        self.render_auto: list[Recording] = []
        self.add_event("Watching USB and card reader.")
        self.update_devices()

    def add_event(self, message):
        self.events.append(f"{datetime.now():%H:%M:%S}  {message}")

    def flight_clip(self, imported=False):
        seconds = float(self.trace["video_end"]) if self.trace is not None else 412
        return Clip(TRACE_CLIP, seconds, 568, imported)

    def trace_matches(self, clip):
        return (self.trace is not None and clip.name == TRACE_CLIP
                and clip.seconds == float(self.trace["video_end"]))

    def update_devices(self):
        for device, connected, identity, detail in (
            (self.drone, self.present and self.has_drone, "BTFL 2026.6.0", "Plug in USB"),
            (self.card, self.present and self.has_card and not self.card_back, "DVR", "Insert the DVR card"),
        ):
            device.lamp = "ready" if connected else "absent"
            device.identity = identity if connected else ""
            device.detail = "" if connected else detail
        if self.scenario == "port-busy" and self.age < 6:
            self.drone.lamp = "attention"
            self.drone.detail = "Port in use. Close Betaflight Configurator."
        if self.import_job:
            for lane in self.import_job.lanes:
                device = {"SD CARD": self.card, "DRONE": self.drone}.get(lane.name)
                if device and device.lamp == "ready" and not lane.failed:
                    device.lamp = "safe" if lane.phase == "Safe to unplug" else "busy"
        self.youtube.identity = "Air75 Pilot"
        self.youtube.lamp = "ready" if self.authorized else "attention"
        uploading = any(r.status == "Publishing" for r in self.recordings)
        self.youtube.detail = ("Publishing" if uploading else "Signed in") if self.authorized else "Sign-in expired"

    @property
    def available_clips(self):
        return [c for c in self.clips if c.disk or self.card.lamp != "absent"]

    @property
    def plan(self):
        clips = [clip for clip in self.available_clips if clip.selected]
        logs = self.flash_logs if self.download and self.drone.lamp in ("ready", "safe") else []
        return clips, logs

    @property
    def running(self):
        return bool(self.import_job and not self.import_job.done) or any(
            r.status in ("Queued", "Rendering", "Publishing") for r in self.recordings
        )

    def add_disk(self):
        number = 1 + sum(clip.disk for clip in self.clips)
        self.clips.append(Clip(f"Disk-{number:02d}.AVI", 168, 219, disk=True))
        self.add_event("Added a clip from disk.")

    def start_import(self):
        clips, logs = self.plan
        if not (clips or logs) or (self.import_job and not self.import_job.done):
            return
        lanes = [
            Lane(name, sum(c.mb for c in clips if c.disk == disk), 45, phase="Copy")
            for name, disk in (("SD CARD", False), ("DISK", True))
            if any(c.disk == disk for c in clips)
        ]
        if logs:
            lanes.append(Lane("DRONE", self.flash, 0.09, phase="Download"))
        self.import_job = Import(clips, [replace(log) for log in logs], lanes,
                                 self.erase and any(l.name != "DISK" for l in lanes), self.auto_render)
        self.add_event("Import started.")
        self.update_devices()

    def reset_import(self):
        self.import_job = None
        self.erase = self.default_erase
        self.download = bool(self.flash) and not self.flash_saved

    def retry_card(self):
        job = self.import_job
        lane = next((lane for lane in job.lanes if lane.failed), None) if job else None
        if lane and not self.card_back:
            job.done, lane.failed, lane.phase = False, False, "Copy"
            lane.elapsed = 0
            self.add_event("Retrying the card copy.")
            self.update_devices()

    def erase_targets(self):
        job = self.import_job
        if not job or job.failed:
            return []
        targets = [clip.name for clip in job.clips if not clip.disk]
        return targets + (["Entire drone flash (complete dump saved)"] if job.logs else [])

    def erase_originals(self):
        if self.import_job and self.import_job.done and self.erase_targets():
            self.import_job.erase = True
            self.import_job.done = False
            self.begin_erase(self.import_job)

    def begin_erase(self, job):
        assert not job.failed and all(lane.verified for lane in job.lanes)
        for lane in job.lanes:
            if lane.name != "DISK":
                lane.phase, lane.hold = "Erase", 3 if lane.name == "DRONE" else 1
        self.add_event("All copies verified. Erasing originals.")

    def tick_import(self, dt):
        job = self.import_job
        if not job or job.done:
            return
        for lane in job.lanes:
            if lane.phase in ("Copy", "Download"):
                lane.elapsed += min(dt, (lane.total - lane.amount) / lane.rate)
                lane.amount = min(lane.total, lane.amount + lane.rate * dt)
                if lane.name == "SD CARD" and self.unplug_once and lane.amount >= lane.total * .4:
                    self.unplug_once, self.card_back = False, self.age + 3.5
                    job.erase = False
                    lane.phase, lane.failed, lane.amount = "Card disconnected at 40%. Partial file removed.", True, 0
                    self.add_event("Card disconnected. Partial copy removed. Nothing erased.")
                elif lane.amount == lane.total:
                    lane.phase = "Decode check" if lane.name == "DRONE" else "Verify"
                    lane.hold = 4
            elif lane.phase in ("Verify", "Decode check", "Erase"):
                lane.elapsed += min(dt, lane.hold)
                lane.hold -= dt
                if lane.hold <= 0:
                    if lane.phase == "Erase":
                        if lane.name == "DRONE":
                            self.flash, self.flash_logs = 0, []
                        else:
                            self.clips = [clip for clip in self.clips if clip not in job.clips]
                    else:
                        lane.verified = True
                        self.add_event(f"{lane.name} verified.")
                        self.save_import_lane(job, lane)
                        if job.erase and lane.name != "DISK":
                            lane.phase = "Verified. Waiting for the drone before erasing" if lane.name == "SD CARD" else "Verified. Waiting for the card before erasing"
                            continue
                    lane.phase = "Safe to unplug" if lane.name != "DISK" else "Verified"
        if job.erase and all(lane.verified for lane in job.lanes) and any(
            lane.phase.startswith("Verified.") for lane in job.lanes
        ):
            self.begin_erase(job)
        if all(lane.verified or lane.failed for lane in job.lanes) and not any(lane.phase == "Erase" for lane in job.lanes):
            for lane in job.lanes:
                if lane.verified and lane.name != "DISK":
                    lane.phase = "Safe to unplug"
            job.done = True
            self.add_event("Import stopped. Verified copies kept." if job.failed else "Import complete.")
            self.finish_import(job)

    def save_import_lane(self, job, lane):
        if lane.name == "DRONE":
            if not self.flash_saved:
                self.saved_logs.extend(job.logs)
                self.pending_logs = job.logs[:]
            self.flash_saved = True
        else:
            for clip in job.clips:
                if clip.disk == (lane.name == "DISK"):
                    clip.imported, clip.selected = True, False

    def finish_import(self, job):
        batch = [self.record(clip) for clip in job.clips if clip.imported
                 and not any(r.clip is clip for r in self.recordings)]
        if batch and self.pending_logs:
            self.prepare_links(batch, self.pending_logs)
        if job.auto_render:
            waiting = [r for r in batch if r in self.link_clips]
            self.render_auto.extend(waiting)
            self.start_render([r for r in batch if r not in waiting])

    def record(self, clip):
        recording = Recording(clip, panels=self.panels, trim=self.trim, number=self.next_number,
                              visibility=self.visibility, playlist=self.playlist)
        self.reroll(recording)
        self.recordings.append(recording)
        return recording

    def prepare_links(self, recordings, logs):
        if len(recordings) == 1:
            recordings[0].logs = list(logs)
            for log in logs:
                log.clip = recordings[0].name
            self.pending_logs = []
        else:
            for log in logs:
                log.clip = recordings[(log.boot - 1) % len(recordings)].name
            self.link_clips, self.link_logs = recordings, list(logs)
            self.link_undo.clear()
            self.suggested = True

    def edit_links(self, recording):
        if recording in self.link_clips:
            return
        logs = recording.logs or self.pending_logs or self.saved_logs
        if logs:
            self.link_clips = [r for r in self.recordings if r is recording or r.status in ("Ready", "Failed")]
            self.link_logs = list(logs)
            self.link_undo.clear()
            self.suggested = False

    def assign(self, logs, digit=None):
        names = [""] + [r.name for r in self.link_clips]
        if digit is None:
            current = logs[0].clip if logs[0].clip in names else ""
            digit = (names.index(current) + 1) % len(names)
        if digit < len(names):
            self.link_undo.append([log.clip for log in self.link_logs])
            for log in logs:
                log.clip = names[digit]
            self.suggested = False

    def undo_links(self):
        if self.link_undo:
            for log, name in zip(self.link_logs, self.link_undo.pop()):
                log.clip = name

    def accept_links(self):
        linked = self.link_clips
        for recording in linked:
            recording.logs = [log for log in self.link_logs if log.clip == recording.name]
            if recording.status == "Failed":
                recording.status, recording.render = "Ready", None
        self.pending_logs = [log for log in self.link_logs if not log.clip]
        self.link_clips, self.link_logs = [], []
        self.add_event("Links saved. Unassigned logs kept.")
        self.start_render(self.render_auto)
        self.render_auto = []

    def reroll(self, recording):
        i = self.track_pick % len(TRACKS)
        recording.tracks = (TRACKS[i], TRACKS[(i + 1) % len(TRACKS)])
        self.track_pick += 2

    def start_render(self, recordings):
        for recording in recordings:
            if recording.status not in ("Ready", "Failed") or recording in self.link_clips:
                continue
            recording.render = self.render_job(recording)
            recording.status, recording.selected = "Queued", False
            self.add_event(f"{recording.name} queued.")

    def render_job(self, recording):
        """Reuse the checklist for seeded reports and recordings entering the queue."""

        seconds = recording.clip.seconds
        frames = round(seconds * 25.0146)
        trimmed = round(seconds * 57 / 412) if recording.telemetry and recording.trim else 0
        recording.chapter_starts = []
        if recording.telemetry:
            for i, fraction in enumerate((0, .13, .32, .44, .68, .84)):
                start = round(seconds * fraction)
                recording.chapter_starts.append((start, start - trimmed * i // 6))
        recording.idle = [(start, start + trimmed * (i + 1) // 6 - trimmed * i // 6)
                          for i, (start, _) in enumerate(recording.chapter_starts)] if trimmed else []
        logs = recording.logs
        arms = f"{len(logs)} logs, {sum(log.seconds for log in logs)} s armed"
        trim = f"-{duration(trimmed)} of {duration(seconds)}, 6 chapters" if trimmed else "Full clip kept, 6 chapters"
        sync_result = "Verified"
        source_fps = 25.0146
        flow_result = f"{frames} frames"
        if recording.telemetry and self.trace_matches(recording.clip):
            it = self.trace
            offset, drift = it["clock"]
            arms = f"{int(it['log_count'])} logs, {float(it['armed_seconds']):.0f} s armed"
            flow_result = f"{int(it['frame_count']):,} frames"
            source_fps = (int(it["frame_count"]) - 1) / seconds
            sync_result = (f"offset {offset:+.3f} s  drift {drift * 1e3:+.2f} ms/s\n"
                           f"sd {float(it['sd']) * 1e3:.1f} ms  {int(it['windows'])} windows")
        frame_result = f"{round((seconds - trimmed) * source_fps / 49)} fps"
        flow_time = SYNC_SCENE_SECONDS[0]
        simulated = "Ratio 1.12, needs 1.30" if recording.telemetry and self.scenario == "sync-fail" else ""
        lock_time = SYNC_SCENE_SECONDS[1] if simulated else sum(SYNC_SCENE_SECONDS[1:])
        steps = [
            Step("DECODE LOGS", 4, arms),
            Step("OPTICAL FLOW", flow_time * JOB_TIME_SCALE, flow_result),
            Step("SYNC LOCK", lock_time * JOB_TIME_SCALE, sync_result),
            Step("TRIM", 4, trim),
            Step("FRAMES", 49, frame_result),
        ] if recording.telemetry else [
            Step("SOUNDTRACK", 4, " · ".join(recording.tracks)),
            Step("COPY", 24, "Original video preserved"),
        ]
        codec = "1920x1080 H.264" if recording.telemetry else "720x576 MJPEG"
        return Job(steps + [Step("VERIFY", 4, codec)], simulated=simulated)

    def render_plain(self, recording):
        recording.panels = "Off"
        self.start_render([recording])

    def text(self, recording, title, templates=None):
        if templates is None and recording.payload is not None:
            return recording.payload[0 if title else 1]
        value = recording.title if title else recording.description
        if value is not None and templates is None:
            return value
        return (templates or self.templates).fill(
            title, n=recording.number, tracklist="\n".join(f"{track} — FPV music library" for track in recording.tracks),
            chapters=recording.chapters,
        ).strip()

    def preview(self):
        return self.recordings[0] if self.recordings else Recording(
            self.flight_clip(), number=self.next_number, tracks=TRACKS[:2],
            chapters="0:00 Takeoff\n1:12 Ridge line\n2:36 Final pack",
        )

    def authorize(self):
        self.authorized, self.auth_days = True, 7
        self.update_devices()
        self.add_event("Browser sign-in complete. YouTube is ready.")

    def add_music(self):
        self.music_new = 0
        self.add_event("Three tracks added to the music library.")

    def start_publish(self, recording):
        if (not self.authorized or recording.status != "Rendered"
                or any(r.publish and r.publish.step for r in self.recordings if r is not recording)):
            return
        if recording.publish is None:
            recording.number = self.next_number
            recording.payload = (self.text(recording, True), self.text(recording, False))
            recording.publish = Job([
                Step("UPLOAD", 32, "Video uploaded"),
                Step("THUMBNAIL", 4, "Thumbnail set"),
                Step("PLAYLIST", 5, "Playlist updated" if recording.playlist != "None" else "No playlist selected"),
            ])
        recording.status = "Publishing"
        self.add_event(f"{recording.name} publishing.")

    def pause_publish(self, recording):
        recording.status = "Rendered"
        self.add_event(f"Publish interrupted. {recording.publish.step.name} pending.")

    def tick_job(self, recording, job, dt, publish=False):
        step = job.step
        job.elapsed += dt
        if job.elapsed < step.seconds:
            return
        if step.name == "SYNC LOCK" and job.simulated:
            recording.status, job.error = "Failed", job.simulated
            self.add_event("NO SYNC LOCK. No video was made.")
            return
        result = step.result.replace("\n", "  ")
        self.add_event(f"{recording.name} · {step.name} · {result}")
        if step.name == "UPLOAD":
            recording.link = f"https://youtu.be/mockfpv{recording.number:04d}"
            self.next_number += 1
            for other in self.recordings:
                if not other.link and other is not recording:
                    other.number = self.next_number
        job.index += 1
        job.elapsed = 0
        if not job.step:
            recording.status = "Published" if publish else "Rendered"
            if not publish and recording.telemetry:
                names = ("Takeoff", "First pass", "Ridge line", "Gate run", "Low pass", "Final pack")
                recording.chapters = "\n".join(f"{duration(start)} {name}"
                                                for (_, start), name in zip(recording.chapter_starts, names))
            self.add_event(f"{recording.name} {recording.status.lower()}.")

    def tick(self):
        now = monotonic()
        dt = (now - self.clock) * self.speed
        self.clock = now
        self.age += dt
        if not self.present and self.age >= 1.5:
            self.present = True
            self.add_event("Drone and DVR card detected.")
        if self.card_back and self.age >= self.card_back:
            self.card_back = 0
            self.add_event("DVR card is back. Ready to retry.")
        self.tick_import(dt * JOB_TIME_SCALE)
        active = next((r for r in self.recordings if r.status == "Rendering"), None)
        if active is None:
            active = next((r for r in self.recordings if r.status == "Queued"), None)
            if active:
                active.status = "Rendering"
        if active:
            self.tick_job(active, active.render, dt * JOB_TIME_SCALE)
        for recording in self.recordings:
            if recording.status == "Publishing":
                self.tick_job(recording, recording.publish, dt * JOB_TIME_SCALE, publish=True)
        self.update_devices()
