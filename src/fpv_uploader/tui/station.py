"""Run device and disk operations in workers and apply their results on the UI thread.

Workers have separate caches for the card and the library. They send progress
and completion through one queue. Only tick and actions called by the UI change
the station. The import's erase boundary shares a lock with Stop and Quit.
"""

import random
import webbrowser
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Lock, Thread
from time import monotonic

from PIL import Image

from .. import importer, link, media, msp, pipeline, sources, tracks, youtube
from ..config import Config, load_config, render_description, render_title, update_config
from ..console import JobObserver
from ..errors import FpvError
from ..importer import Device as ImportDevice, Phase
from ..state import State, file_sha256, load_state
from ..sync import SyncError
from .model import PANELS, Clip, Device, ImportJob, ImportPlan, Job, Lane, Links, Log, Recording, Status, SyncTrace, Templates, metadata_error

POLL_SECONDS = 1
PORT_RETRY_SECONDS = 4
PROGRESS_INTERVAL = 0.1
EVENT_LIMIT = 2000
TRACE_LIMIT = 5  # recordings that keep their sync trace in memory


class Stopped(FpvError):
    """A worker reached a cancellation checkpoint."""


def _error_text(error):
    return (str(error) or type(error).__name__) if error else ""


def _ffprobe(cfg):
    with suppress(FpvError):
        return media.resolve_ffprobe(cfg)


def _duration(ffprobe, path):
    if ffprobe is not None:
        with suppress(FpvError):
            return media.video_duration(ffprobe, path)


def _thumbnail(path, previous, current):
    try:
        stamp = path, importer.file_stamp(path)
        image = previous.get(stamp)
        if image is None:
            with Image.open(path) as source:
                image = source.convert("RGB")
                image.thumbnail((240, 160))
        current[stamp] = image
        return image
    except (OSError, ValueError):
        return None


class Station:
    def __init__(self, config_path: Path, *, clock=monotonic):
        self.config_path, self.clock = config_path, clock
        self.cfg: Config | None = None
        self.state = State(audio_cursor=0)
        self.config_error = ""
        self.drone = Device(detail="Plug in USB")
        self.card = Device(detail="Insert the DVR card")
        self.youtube = Device(detail="Checking sign-in")
        self.flash = self.flash_total = 0
        self.port = None
        self.card_root = None
        self.download, self.erase, self.auto_render = True, True, True
        self.clips: list[Clip] = []
        self.recordings: list[Recording] = []
        self.import_job: ImportJob | None = None
        self.links: Links | None = None
        self.link_error = ""
        self.playlists: dict[str, str] = {}
        self.events = deque(["Watching USB and card reader."], maxlen=EVENT_LIMIT)
        self.event_count = len(self.events)
        self.working = {}
        self._threads = ThreadPoolExecutor(thread_name_prefix="station")
        self._events = SimpleQueue()
        self._port_lock = Lock()
        self._erase_lock = Lock()
        self._erase_started = False
        self.stopping = False
        self._started = False
        self._next_poll = 0
        self._probe_after = 0
        self._revision = 0
        self._loaded = -1
        self._card_revision = 0
        self._media_cache = {}
        self._card_cache = {}
        self._card_scan = None
        self._image_cache = {}
        self._render_queue = deque()
        self._traced = []
        self._linking = self._previewing = None
        self._auto_folders = set()
        self.auto = False
        self.auto_job: ImportJob | None = None
        self.batch: deque[Recording] = deque()
        self.batch_total = 0
        self.last_upload: Recording | None = None
        self.flow_error = ""
        self._settings = {}
        self._preview_error = None

    def add_event(self, message):
        self.events.append(str(message))
        self.event_count += 1

    def _submit(self, name, work, finished):
        if self.stopping or name in self.working:
            return False

        def run():
            result = error = None
            try:
                result = work()
            except Exception as exc:
                error = exc
            self._events.put((self._finish, (name, finished, result, error)))

        self.working[name] = self._threads.submit(run)
        return True

    def _finish(self, name, finished, result, error):
        self.working.pop(name)
        if error:
            self.add_event(_error_text(error))
        finished(result, error)

    def start(self):
        self._started = True

    def tick(self, *, allow_flow=True):
        while True:
            try:
                handle, args = self._events.get_nowait()
            except Empty:
                break
            handle(*args)
        if not self._started or self.stopping:
            return
        if self._loaded != self._revision and "reload" not in self.working:
            self._reload()
        if self.cfg is not None and self.clock() >= self._next_poll and "poll" not in self.working:
            self._next_poll = self.clock() + POLL_SECONDS
            self._poll()
        self._start_next_render()
        self._save_settings()
        if allow_flow:
            self.advance_flow()

    @property
    def auto_wait(self):
        if not self.authorized or not self.cfg or not self.cfg.playlist_id:
            return "Set up YouTube in Publish"
        if self.cfg.overlay_style == "off":
            return "Enable telemetry in Render"
        if not self.card_root or not self.card_loaded or len(self.clips) != 1 or self.clips[0].imported or not self.clips[0].size:
            return "Waiting for exactly one new clip"
        if not self.clips[0].seconds:
            return "Cannot read the clip duration"
        if not self.port or not self.flash or self.drone.lamp not in ("ready", "safe"):
            return "Waiting for blackbox data"
        return ""

    def stop_flow(self, error=""):
        self.auto = False
        self.auto_job = None
        self.batch.clear()
        if error:
            self.flow_error = error
            if error != self.events[-1]:  # _finish has already logged a worker's error
                self.add_event(error)

    def set_auto(self, enabled):
        if not enabled:
            self.stop_flow()
            if self.active(Status.PUBLISHING):
                self.add_event("Auto off. Current upload continues. Press Esc to stop it.")
        elif not self.running and not self.batch and self.cfg and not self.config_error:
            if self.import_job:
                self.reset_import()
            self.flow_error = ""
            self.auto = True

    def advance_flow(self):
        """Continue only after the previous worker's state has landed on disk and been rescanned."""
        if not (self.auto or self.batch) or self.stopping:
            return
        if self.config_error:
            self.stop_flow(self.config_error)
            return
        if self._loaded != self._revision or self.working.keys() & {"settings", "account", "publish"}:
            return
        if self.batch:
            self._publish_next()
            return
        if self.auto_job is None:
            if not self.running and not self.auto_wait and not self.working.keys() & {"card", "probe", "poll"}:
                if self.start_import(automatic=True):
                    self.auto_job = self.import_job
            return
        job = self.auto_job
        if not job.done:
            return
        if job.error:
            self.stop_flow(job.error)
            return
        record = self.imported_record(job)
        if not record or not record.source.logs or record.status not in (Status.QUEUED, Status.RENDERING, Status.RENDERED):
            self.stop_flow((record and record.render and record.render.error) or "Auto stopped. Check Render.")
        elif record.status == Status.RENDERED:
            # The panels setting can change between the import and the render.
            if not record.sidecar or record.sidecar.settings["overlay_style"] == "off":
                self.stop_flow("Auto stopped. The video was rendered without telemetry.")
            else:
                self.start_batch([record])

    def start_batch(self, records):
        """Freeze membership and order. Each upload needs a fresh playlist number."""
        if self.batch or not records or self.stopping:
            return
        self.flow_error = ""
        self._preview_error = None  # an explicit publish also retries a failed preview
        self.batch_total = len(records)
        self.batch.extend(records)
        self._publish_next()

    def _publish_next(self):
        record = self.batch[0]
        if (self.get(record.name) is not record or not self.authorized or not self.cfg.playlist_id
                or record.status not in (Status.RENDERED, Status.RESUME)):
            self.stop_flow("Publication paused. Check the queue and YouTube account.")
            return
        if not self.can_publish(record):
            return
        if record.status == Status.RENDERED:
            if self.preview_failed(record):
                self.stop_flow("Preview failed. Retry in Publish.")
                return
            if record.preview is None:
                self.prepare_publish(record)
                return
            error = metadata_error(self.text(record, True), self.text(record, False))
            if error or record.review_number is not None:
                self.stop_flow(error or "Flight number changed. Review the edited text.")
                return
        self.start_publish(record)

    def reload(self, *, card_changed=False):
        self._revision += 1
        if card_changed:
            self._card_revision += 1
            self._next_poll = 0

    def _reload(self):
        revision = self._revision

        def work():
            cfg = load_config(self.config_path)
            state = load_state(cfg.state_file)
            self._events.put((apply_config, (cfg, state)))
            result = sources.scan(cfg)
            records = []
            cache, images = {}, {}
            ffprobe = _ffprobe(cfg)
            seen = set()
            for item in result.sources:
                try:
                    stamp = importer.file_stamp(item.video)
                    cached = self._media_cache.get(stamp)
                    if cached is None:
                        cached = file_sha256(item.video), _duration(ffprobe, item.video)
                    digest, seconds = cache[stamp] = cached
                    current = pipeline.source_status(cfg, state, item, digest)
                    if current.record:
                        seen.add(digest)
                    status = {
                        pipeline.SourceState.NOT_RENDERED: Status.READY,
                        pipeline.SourceState.RENDERED: Status.RENDERED,
                        pipeline.SourceState.UPLOAD_PENDING: Status.RESUME,
                        pipeline.SourceState.ARCHIVE_PENDING: Status.RESUME,
                    }[current.status]
                    image = None
                    if current.sidecar:
                        name = sources.output_name(current.record.source) if current.record else item.output_name
                        path = pipeline.thumbnail_path(pipeline.render_path(cfg, name))
                        image = _thumbnail(path, self._image_cache, images)
                    clip = Clip(item.video, stamp[2], seconds)
                    records.append(Recording(item.relative, status, clip, item, digest, current.sidecar,
                                             current.record, image, selected=status == Status.READY))
                except Exception as exc:
                    records.append(Recording(item.relative, Status.PROBLEM, problem=_error_text(exc)))
            records.extend(Recording(path.name, Status.LINK, folder=path) for path in result.needs_link)
            records.extend(Recording(path.name, Status.PROBLEM, problem=str(exc)) for path, exc in result.errors.items())
            names = {r.name for r in records}
            for digest, record in reversed(state.videos.items()):
                if digest in seen:
                    continue
                # The playlist is the last upload step. Uploads from before custom thumbnails have an entry
                # there without a thumbnail, and nothing is left to do for them.
                name = f"{record.source} · #{record.index}" if record.source in names else record.source
                names.add(name)
                records.append(Recording(name, Status.PUBLISHED if record.playlist_item_id else Status.PROBLEM,
                                         digest=digest, record=record, problem="Source missing. Restore it to resume."))
            self._media_cache, self._image_cache = cache, images
            return records, result.notes

        def apply_config(cfg, state):
            if revision != self._revision:
                return
            old = self.cfg
            if old:
                if any(getattr(cfg, name) != getattr(old, name) for name in (
                    "playlist_id", "title_template", "description_template", "tracklist_line", "chapters_heading",
                )):
                    self._preview_error = None
                    for record in self.recordings:
                        record.drop_preview()
                if (cfg.videos_dir, cfg.done_dir) != (old.videos_dir, old.done_dir):
                    self._card_revision += 1
            if old is None or self.erase == old.import_erase:
                self.erase = cfg.import_erase
            self.cfg, self.state, self.config_error = cfg, state, ""
            if old is None:
                self.account()

        def finished(result, error):
            if revision != self._revision:
                return
            self._loaded = revision
            if error:
                self.config_error = _error_text(error)
                return
            records, notes = result
            previous = {r.name: r for r in self.recordings}
            for i, record in enumerate(records):
                old = previous.get(record.name)
                if old and old.status in (Status.RENDERING, Status.PUBLISHING):
                    records[i] = old
                elif old and old.digest and old.digest == record.digest:
                    # Preserve the selected recording and draft when the disk
                    # reload lands while a confirmation dialog is open.
                    if old.sidecar != record.sidecar:
                        old.drop_preview()
                        old.thumbnail_index = None
                    old.source, old.clip = record.source, record.clip
                    old.sidecar, old.record = record.sidecar, record.record
                    # The preview worker may have a newer JPEG than the scan.
                    if self._previewing is not old and not old.preview:
                        old.image = record.image
                    if not (old.status == Status.QUEUED and record.status in (Status.READY, Status.RENDERED)
                            or old.status == Status.FAILED and record.status == Status.READY):
                        old.status = record.status
                    records[i] = old
            records.extend(r for r in self.active_recordings if not any(current.name == r.name for current in records))
            self.recordings = records
            for note in notes:
                self.add_event(note)
            waiting = [r for r in records if r.status == Status.READY and r.source.folder in self._auto_folders]
            self._auto_folders.difference_update(r.source.folder for r in waiting)
            self.start_render(waiting)

        self._submit("reload", work, finished)

    @property
    def running(self):
        return bool(self.working.keys() - {"poll", "card", "probe", "reload", "preview", "account"})

    @property
    def settled(self):
        return not self.working

    @property
    def erasing(self):
        with self._erase_lock:
            return self._erase_started

    def stop_import(self):
        job = self.import_job
        with self._erase_lock:
            if self._erase_started:
                return False
            if job and not job.done:
                job.cancelled.set()
            return True

    def stop_render(self, *, clear_queue=False):
        if record := self.active(Status.RENDERING):
            record.render.cancelled.set()
        if clear_queue:
            self._render_queue.clear()
            for r in self.recordings:
                if r.status == Status.QUEUED:
                    r.status, r.selected = Status.READY, True

    def request_shutdown(self):
        if not self.stop_import():
            return False
        self.stopping = True
        self.stop_render(clear_queue=True)
        self.stop_publish()
        return True

    def close(self):
        self.request_shutdown()
        self.stopping = True
        self._threads.shutdown(cancel_futures=True)

    @property
    def importing(self):
        return self.import_job is not None and not self.import_job.done

    def _poll(self):
        cfg, mounted, importing = self.cfg, self.card_root, self.importing

        def work():
            ports = msp.stm32_ports()
            if importing:
                return ports, mounted if mounted and mounted.is_dir() else None, None, ""
            try:
                root, paths = importer.find_dvr_videos(cfg)
                return ports, root, [(path, importer.file_stamp(path)) for path in paths], ""
            except importer.NoCardError:
                return ports, None, [], ""
            except FpvError as exc:
                return ports, None, [], str(exc)
            except OSError:
                return ports, None, [], "The DVR card was disconnected."

        def finished(result, error):
            if error or self.stopping:
                return
            ports, root, stamps, detail = result
            port = self.port if self.port in ports else next(iter(ports), None)
            if port != self.port:
                self.port, self.flash, self.flash_total = port, 0, 0
                self._probe_after = 0
                self.drone = Device(detail="Checking blackbox" if port else "Plug in USB",
                                    lamp="attention" if port else "absent")
            if port and self.clock() >= self._probe_after and not self.importing:
                self._probe(port)
            if root != self.card_root:
                # An ejected card leaves the system before the user removes it from the reader.
                ejected = root is None and self.card.lamp == "safe"
                self.card_root = root
                self.card = (Device(detail="Ejected", lamp="safe") if ejected else
                             Device("DVR" if root else "", "Reading clips" if root else
                                    detail or "Insert the DVR card", "ready" if root else "absent"))
                self.clips = []
                self._card_scan = None
            elif not root and self.card.lamp != "safe":
                self.card.detail = detail or "Insert the DVR card"
            if root and stamps is not None and not self.importing:
                self._read_card(root, stamps)

        self._submit("poll", work, finished)

    def _read_card(self, root, stamps):
        cfg, revision = self.cfg, self._card_revision
        scan = root, revision, stamps
        if scan == self._card_scan:
            return
        self._card_scan = None  # never import against stale clip metadata if the new scan fails

        def work():
            index = importer.imported_video_index(cfg) if stamps else {}
            ffprobe = _ffprobe(cfg)
            cache, clips = {}, []
            for path, stamp in stamps:
                size = stamp[2]
                seconds = self._card_cache[stamp] if stamp in self._card_cache else _duration(ffprobe, path)
                cache[stamp] = seconds
                saved = importer.already_imported(cfg, path, index=index)
                clips.append(Clip(path, size, seconds, saved, not saved))
            self._card_cache = cache
            return clips

        def finished(clips, error):
            if error or self.importing or root != self.card_root or revision != self._card_revision:
                return
            selected = {(c.path, c.size, c.imported): c.selected for c in self.clips}
            for c in clips:
                c.selected = selected.get((c.path, c.size, c.imported), c.selected)
            self.clips = clips
            self._card_scan = scan

        self._submit("card", work, finished)

    def _probe(self, port):
        def work():
            # The same lock covers opening the serial port for the whole import.
            with self._port_lock:
                return importer.probe_drone(port)

        def finished(result, error):
            if self.port != port:
                return
            if error:
                self.drone.lamp = "attention"
                busy = isinstance(error, msp.PortBusy)
                self.drone.short_detail = "Port in use" if busy else ""
                self.drone.detail = "Port in use. Close Betaflight Configurator." if busy else str(error)
                self._probe_after = self.clock() + PORT_RETRY_SECONDS
            else:
                self.drone.short_detail = ""
                self.drone.identity, flash = result
                self.flash, self.flash_total = flash.used if flash.supported else 0, flash.total
                ready = flash.ready or not flash.supported
                self.drone.lamp, self.drone.detail = ("ready", "") if ready else ("attention", "Blackbox flash is busy.")
                self._probe_after = float("inf") if ready else self.clock() + PORT_RETRY_SECONDS

        self._submit("probe", work, finished)

    @property
    def retrying_import(self):
        return bool(self.import_job and self.import_job.error)

    @property
    def plan(self):
        if self.retrying_import:
            old = self.import_job.plan
            previous = {(c.path, c.size) for c in old.clips}
            clips = tuple(c for c in self.clips if (c.path, c.size) in previous and not c.imported)
            use_blackbox, erase = bool(old.port), old.erase
        else:
            clips = tuple(c for c in self.clips if c.selected)
            use_blackbox, erase = self.download, self.erase
        port = self.port if use_blackbox and self.flash and self.drone.lamp in ("ready", "safe") else None
        selected = {c.path for c in clips}
        skipped = [c.path for c in self.clips if c.path not in selected]
        imported = {c.path for c in self.clips if c.imported}
        erase_flash = bool(erase and port and importer.may_erase_flash(selected, skipped, imported.__contains__))
        return ImportPlan(self.card_root, clips, port, erase, erase_flash)

    @property
    def card_loaded(self):
        return bool(self._card_scan and self._card_scan[:2] == (self.card_root, self._card_revision))

    @property
    def can_import(self):
        return (self.cfg is not None and not self.config_error and self.card_root is not None
                and (not self.retrying_import or self.import_job.plan.card == self.card_root)
                and self.card_loaded and bool(self.plan.clips)
                and (self.import_job is None or self.retrying_import) and not self.stopping)

    def reset_import(self):
        self.import_job = None
        if self.card_root is None:
            self.card = Device(detail="Insert the DVR card")
        self.erase, self.download = self.cfg.import_erase, True

    def start_import(self, shown: ImportPlan | None = None, *, automatic=False):
        plan = self.plan
        if automatic:
            if self.auto_wait or self.import_job or not self.auto:
                return False
            plan = ImportPlan(self.card_root, tuple(self.clips), self.port, True, True)
        elif not self.can_import or (shown is not None and shown != plan):
            return False
        cfg, retrying = self.cfg, self.retrying_import
        lanes = {ImportDevice.CARD: Lane(ImportDevice.CARD)}
        lanes[ImportDevice.CARD].meter.total = sum(c.size for c in plan.clips)
        if plan.port:
            lanes[ImportDevice.DRONE] = Lane(ImportDevice.DRONE)
            lanes[ImportDevice.DRONE].meter.total = self.flash
        job = self.import_job = ImportJob(plan, automatic or self.auto_render, lanes)

        def status(device, phase):
            if device == ImportDevice.CARD and phase == Phase.ERASING:
                with self._erase_lock:
                    if job.cancelled.is_set():
                        raise Stopped("Import cancelled.")
                    self._erase_started = True
            self._events.put((self._import_status, (job, device, phase)))

        def out(message):
            self._events.put((self.add_event, (message,)))

        def event(update):
            self._events.put((self._import_event, (job, update)))

        def work():
            # A card-only import can run while the port is being probed.
            with self._port_lock if plan.port else nullcontext():
                return importer.run_import(
                    cfg, keep=not plan.erase, no_blackbox=not plan.port, port=plan.port, card=plan.card,
                    videos=[c.path for c in plan.clips], cancelled=job.cancelled,
                    out=out, progress=lambda device: self._progress(lanes[device].meter.update),
                    status=status, keep_flash=not plan.erase_flash, event=event, single_flight=automatic,
                )

        def finished(result, error):
            with self._erase_lock:
                self._erase_started = False
            job.done, job.error = True, _error_text(error)
            if error:
                for lamp in (self.card, self.drone):
                    if lamp.lamp == "busy":
                        lamp.lamp, lamp.detail, lamp.phase = "attention", "Check the import result", None
            else:
                job.folders = (result.folder,)
                if job.auto_render:
                    self._auto_folders.add(result.folder)
            self.reload(card_changed=True)

        self.flow_error = ""
        self.add_event("Retrying import." if retrying else "Import started.")
        return self._submit("import", work, finished)

    def _import_status(self, job, device, phase):
        job.lanes[device].phase = phase
        if device == ImportDevice.CARD:
            lamp, current, expected = self.card, self.card_root, job.plan.card
        else:
            lamp, current, expected = self.drone, self.port, job.plan.port
        if current == expected:
            lamp.phase = phase
            lamp.lamp = {Phase.SAFE: "safe", Phase.EJECT_REQUIRED: "attention"}.get(phase, "busy")

    def _import_event(self, job, event):
        self.add_event(importer.import_event_message(event))
        if isinstance(event, importer.FlashEmpty) and self.port == job.plan.port:
            self.flash = 0

    def _progress(self, apply):
        last = float("-inf")
        started = self.clock()

        def update(amount, total):
            nonlocal last
            at = self.clock()
            if at - last >= PROGRESS_INTERVAL or amount >= total:
                self._events.put((apply, (amount, total, at, started)))
                last = at

        return update

    def get(self, name):
        return next((r for r in self.recordings if r.name == name), None)

    def imported_record(self, job, *statuses):
        """Return the first recording of an import, optionally only in the given statuses."""
        return next((r for r in self.recordings if r.source and r.source.folder in job.folders
                     and (not statuses or r.status in statuses)), None)

    @property
    def active_recordings(self):
        return [r for r in self.recordings if r.status in (Status.RENDERING, Status.PUBLISHING)]

    def active(self, status):
        return next((r for r in self.recordings if r.status == status), None)

    def conflict(self, record):
        return any(other is not None and (
            record.name == other.name or (record.source and other.source
                and (record.digest == other.digest or record.source.output_name == other.source.output_name))
        ) for other in (*self.active_recordings, self._previewing)) or bool(
            self._linking is not None and record.source and record.source.folder == self._linking
        )

    def start_render(self, records):
        for r in records:
            if (self.cfg and not self.config_error and r.source and not self.conflict(r)
                    and r.status in (Status.READY, Status.FAILED, Status.RENDERED)):
                self.flow_error = ""
                r.status, r.selected = Status.QUEUED, False
                self._render_queue.append(r.name)

    def _start_next_render(self):
        if self.active(Status.RENDERING) is not None or not self._render_queue or self._loaded != self._revision:
            return
        record = self.get(self._render_queue.popleft())
        if record is None or record.status != Status.QUEUED:
            return
        if self.conflict(record):
            self._render_queue.append(record.name)
            return
        cfg = replace(self.cfg, overlay_style=PANELS[self.panels_for(record)], trim_idle=self.trim_for(record))
        source = record.source if cfg.overlay_style != "off" else replace(record.source, logs=[])
        job = record.render = Job()
        record.render_frame = None
        record.trace = SyncTrace()
        record.status = Status.RENDERING
        job.begin("PREPARE")
        available = [r.source for r in self.recordings if r.source]
        observer = StationObserver(self, job, record)

        def work():
            binaries = media.resolve_binaries(cfg)
            catalog = pipeline.render_tracks(cfg, observer.message)
            state = load_state(cfg.state_file)
            if record.digest in state.videos:
                raise FpvError("An upload already exists for this recording.")
            index = pipeline.next_index(cfg, state, ())
            sidecar = pipeline.render_source(
                cfg, source, record.digest, binaries=binaries, tracks=catalog, rng=random.Random(),
                audio_cursor=pipeline.next_audio_cursor(cfg, state, available), thumbnail_index=index, observer=observer,
            )
            observer.message(f"Rendered video: {pipeline.render_path(cfg, source.output_name)}")
            return sidecar, index

        def finished(result, error):
            job.done, job.error = True, _error_text(error)
            record.render_frame = None
            record.sync_failed = isinstance(error, SyncError)
            record.trace.thin()  # a render that failed during optical flow ends the stage too
            record.status = Status.FAILED if error else Status.RENDERED
            if not error:
                record.sidecar, record.thumbnail_index = result
                record.drop_preview()
            self.reload()

        self._submit("render", work, finished)

    def _job_message(self, job, message):
        self.add_event(message)
        if job.step and (result := message.strip()):
            job.step.result = result

    def _sync_item(self, record, item):
        if not record.trace:
            traced = [r for r in self._traced if r is not record and r.trace]
            traced.append(record)
            for old in traced[:-TRACE_LIMIT]:
                old.trace = SyncTrace()
            self._traced = traced[-TRACE_LIMIT:]
        record.trace.add(item, self.clock())

    def can_link(self, record):
        return bool(record and not self.conflict(record) and not self.config_error and "link" not in self.working
                    and (record.status == Status.LINK
                         or (record.sync_failed and record.source and len(record.source.logs) == 1)))

    def inspect_links(self, record):
        if not self.can_link(record):
            return
        cfg = self.cfg
        folder = record.source.folder if record.source else record.folder
        if self.links and self.links.folder == folder:
            return
        self.links, self.link_error = None, ""
        self._linking = folder

        def work():
            videos, logs = link.inspect_folder(cfg, folder)
            return Links(folder, [Clip(video.path, 0, video.duration) for video in videos],
                         [Log(log.number, log.power_cycle, log.duration,
                              "—" if log.max_throttle is None else f"{log.max_throttle:.0%}") for log in logs])

        def finished(result, error):
            self._linking = None
            self.links, self.link_error = result, _error_text(error)

        self._submit("link", work, finished)

    def accept_links(self):
        if not self.links or "link" in self.working:
            return False
        room, cfg = self.links, self.cfg
        if any(r.source.folder == room.folder for r in self.active_recordings):
            return False
        self._linking = room.folder
        mapping = room.mapping

        def finished(result, error):
            self._linking = None
            self.link_error = _error_text(error)
            if not error:
                self.links = None
                if room.folder in self._auto_folders:
                    self._auto_folders.remove(room.folder)
                    self._auto_folders.update(result.folders)
                if self.import_job and room.folder in self.import_job.folders:
                    self.import_job.folders = tuple(result.folders)
                self.add_event(f"Links saved. Complete blackbox dump archived in {result.archive}.")
            self.reload(card_changed=error is None)

        return self._submit("link", partial(link.apply_links, cfg, room.folder, mapping), finished)

    def account(self, *, sign_in=False):
        cfg = self.cfg
        if cfg is None or "account" in self.working or self.active(Status.PUBLISHING) is not None:
            return
        self.youtube.detail = "Signing in in your browser…" if sign_in else "Checking sign-in"

        def work():
            status = "ready" if sign_in else youtube.authorization(cfg)
            if status != "ready":
                return status, "", {}
            client = youtube.connect(cfg, interactive=sign_in)
            return status, client.channel_title(), {
                str(row["id"]): str(row["title"]) for row in client.list_my_playlists()
            }

        def finished(result, error):
            if error:
                self.youtube.lamp, self.youtube.detail = "attention", _error_text(error)
            else:
                status, channel, self.playlists = result
                detail = "Signed in" if status == "ready" else status.capitalize()
                self.youtube = Device(channel, detail, "ready" if channel else "attention")
                if sign_in:
                    self._preview_error = None
            if sign_in:
                self.reload()

        self._submit("account", work, finished)

    @property
    def authorized(self):
        return self.youtube.lamp == "ready"

    @property
    def playlist_label(self):
        playlist = self.cfg.playlist_id if self.cfg else None
        return self.playlists.get(playlist, playlist) if playlist else "Choose a playlist"

    def retry_preview(self, record):
        self._preview_error = None
        self.flow_error = ""
        self.prepare_publish(record)

    def prepare_publish(self, record):
        cfg = self.cfg
        if not (cfg and record and record.status == Status.RENDERED and record.sidecar and self.authorized
                and cfg.playlist_id and record.preview is None) or self.config_error or "settings" in self.working:
            return
        key = (record.name, record.digest, cfg.playlist_id)
        if key == self._preview_error:
            return
        if self.conflict(record) or "preview" in self.working:
            return
        sidecar, source = record.sidecar, record.source
        image, thumbnail_index = record.image, record.thumbnail_index
        self._previewing = record

        def work():
            state = load_state(cfg.state_file)
            client = youtube.connect(cfg, interactive=False)
            preview = pipeline.preview_with_thumbnail(
                cfg, source, sidecar, client.playlist_titles(cfg.playlist_id), state,
                thumbnail_index=thumbnail_index if image is not None else None,
            )
            path = pipeline.thumbnail_path(pipeline.render_path(cfg, source.output_name))
            return preview, image if preview.index == thumbnail_index and image is not None else _thumbnail(path, {}, {})

        def finished(result, error):
            self._previewing = None
            current = self.get(record.name)
            if not current or current.digest != record.digest or self.cfg != cfg:
                return
            if error:
                self._preview_error = key
                self._auth_error(error)
            else:
                self._preview_error = None
                current.preview, current.image = result
                current.thumbnail_index = current.preview.index
                if current.review_number == current.preview.index:
                    current.review_number = None
                if current.review_number is not None:
                    self.add_event(f"Flight number changed from {current.review_number} to {current.preview.index}. "
                                   "Review the new preview. Your edits are kept.")

        self._submit("preview", work, finished)

    def preview_failed(self, record):
        return self.cfg and self._preview_error == (record.name, record.digest, self.cfg.playlist_id)

    def _auth_error(self, error):
        if isinstance(error, youtube.AuthorizationNeeded):
            self.youtube.lamp, self.youtube.detail = "attention", str(error)

    def can_publish(self, record):
        return (not self.config_error and self.active(Status.PUBLISHING) is None and not self.conflict(record)
                and record.status in (Status.RENDERED, Status.RESUME) and self.cfg and self.cfg.playlist_id
                and self.get(record.name) is record and self._loaded == self._revision
                and "settings" not in self.working and "account" not in self.working)

    def start_publish(self, record):
        if not (self.authorized and self.can_publish(record)):
            return
        cfg, source = self.cfg, record.source
        resuming = record.status == Status.RESUME
        preview = record.preview
        if record.status == Status.RENDERED:
            if preview is None:
                return
            preview = replace(preview, title=self.text(record, True), description=self.text(record, False))
        visibility = record.visibility.lower()
        job = record.publish = Job()
        job.begin("PREPARE")
        record.status = Status.PUBLISHING
        observer = StationObserver(self, job)

        def work():
            state = load_state(cfg.state_file)
            if resuming and record.digest not in state.videos:
                raise FpvError("The saved upload is missing from the state file. Restore it to resume.")
            client = youtube.connect(cfg, interactive=False)
            return pipeline.publish_source(
                cfg, source, record.digest, state=state, state_path=cfg.state_file, client=client,
                privacy=visibility, preview=preview, sidecar=record.sidecar, observer=observer,
            )

        def finished(result, error):
            job.done, job.error = True, _error_text(error)
            record.status = Status.RENDERED if error else Status.PUBLISHED
            if error:
                self.stop_flow(job.error)
                self._auth_error(error)
                if isinstance(error, pipeline.StalePublishPreview):
                    record.review_number, record.preview = preview.index, None
                    self.retry_preview(record)
            else:
                record.record = result
                self.last_upload = record
                if self.batch and self.batch[0] is record:
                    self.batch.popleft()
                    if self.batch:
                        self.batch[0].drop_preview()
                    elif self.auto_job:
                        self.auto_job = None
                        self.reset_import()
                        self._probe_after = 0
            self.reload(card_changed=True)

        self._submit("publish", work, finished)

    def stop_publish(self):
        self.stop_flow()
        if record := self.active(Status.PUBLISHING):
            record.publish.cancelled.set()

    @property
    def templates(self):
        return Templates(self.cfg.title_template, self.cfg.description_template)

    def text(self, record, title, templates=None):
        if templates is None:
            if record.record:
                return record.record.title if title else ""
            field = "title" if title else "description"
            edited = getattr(record, field)
            return edited if edited is not None else getattr(record.preview, field, "")
        cfg = replace(self.cfg, title_template=templates.title, description_template=templates.description)
        number = record.number or pipeline.next_index(cfg, self.state, [])
        sidecar = record.sidecar
        if title:
            return render_title(cfg, number)
        return render_description(cfg, number, sidecar.tracks if sidecar else [], sidecar.chapters if sidecar else "")

    def panels_for(self, record=None):
        default = record.sidecar.settings["overlay_style"] if record and record.sidecar else self.cfg.overlay_style
        return (record and record.panels) or next((label for label, style in PANELS.items() if style == default), "OSD")

    def trim_for(self, record=None):
        if record and record.trim is not None:
            return record.trim
        return record.sidecar.settings["trim_idle"] if record and record.sidecar else self.cfg.trim_idle

    def change_config(self, **changes):
        if self.cfg and not self.config_error:
            self._settings.update({k: v for k, v in changes.items() if getattr(self.cfg, k) != v})
            self._save_settings()

    def _save_settings(self):
        if not self._settings or "settings" in self.working or self.stopping:
            return
        changes, self._settings = self._settings, {}

        def finished(_, error):
            if not error:
                self.add_event("Settings saved.")
            self.reload()

        self._submit("settings", partial(update_config, self.config_path, changes), finished)

    def add_music(self):
        cfg = self.cfg
        if not cfg or self.config_error:
            return

        def work():
            return tracks.sync_tracks(cfg, media.resolve_ffprobe(cfg))

        def finished(added, error):
            if not error:
                self.add_event(f"Added {len(added)} music track(s)." if added else "Music library is up to date.")
            self.reload()

        self._submit("music", work, finished)

    def open(self, target):
        def work():
            if not webbrowser.open(target):
                raise FpvError(f"Cannot open {target}.")

        self._submit("open", work, lambda *_: None)


class StationObserver(JobObserver):
    """Send updates in stage order, leaving all job state on the UI thread."""

    PREVIEW_INTERVAL = 0.5  # seconds between live preview samples

    def __init__(self, station, job, record=None):
        self.station, self.job, self.record = station, job, record
        self.wants_sync = self.wants_preview = record is not None
        self._preview_at = float("-inf")
        self._sampler = None

    def preview(self, source, seconds, frames=None):
        """Sample on a side thread, at most one at a time, so that the render never waits for the picture."""
        if self.record is None:
            return
        now = self.station.clock()
        if now < self._preview_at or (self._sampler and self._sampler.is_alive()):
            return
        self._preview_at = now + self.PREVIEW_INTERVAL
        with suppress(Exception):  # The preview is optional. It must not fail the render.
            from . import preview as live

            seconds, output, telemetry = live.snapshot(frames, seconds)

            def sample():
                frame = live.PreviewFrame(live.read_picture(source, seconds), seconds, output, telemetry)
                self.station._events.put((self._show_preview, (frame,)))

            self._sampler = Thread(target=sample, name="render-preview", daemon=True)
            self._sampler.start()

    def _show_preview(self, frame):
        # A sample can arrive after its render ended or after another one started.
        if self.record.render is self.job and not self.job.done and not self.job.cancelled.is_set():
            self.record.render_frame = frame

    def sync(self, item):
        self.station._events.put((self.station._sync_item, (self.record, item)))

    def stage(self, name):
        self.station._events.put((self.job.begin, (name,)))
        self.progress = self.station._progress(self._update)

    def _update(self, *args):
        self.job.step.meter.update(*args)

    def message(self, text):
        self.station._events.put((self.station._job_message, (self.job, text)))

    def check(self):
        if self.job.cancelled.is_set():
            raise Stopped("Stopped.")
