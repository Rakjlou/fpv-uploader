# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`fpv-uploader` is a Python CLI that takes FPV drone DVR videos (`.AVI`, MJPEG). It replaces their audio with music from `tracks/`, numbers each flight, uploads the video to YouTube and puts it at the top of a playlist. When a video comes with Betaflight blackbox logs, the tool syncs the video to the gyro and renders telemetry panels around it. It was developed on Windows and is being ported to macOS. The README is the user documentation, written in Simplified Technical English.

## Commands

```sh
uv sync                                   # install deps (Python ≥ 3.12, uv-managed)
uv run pytest -q                          # full suite (ffmpeg/ffprobe on PATH, otherwise media tests skip)
uv run pytest tests/test_pipeline.py::test_name   # single test
uv run fpv-uploader render --state /tmp/state-test.json   # render to output/ without YouTube/state/moves
uv run fpv-uploader publish               # publish finished renders and resume pending steps
uv run fpv-uploader run                   # render as needed and publish
uv run fpv-uploader import --keep         # import a flight without erasing SD card or drone flash
uv run fpv-uploader import --no-blackbox  # import DVR videos without opening the drone
uv run fpv-uploader link FOLDER           # list videos and number the usable blackbox logs
uv run fpv-uploader link FOLDER PICT1=1-3 PICT2=4,6 PICT3=none  # link every video
uv run fpv-uploader tracks sync           # add new files in tracks/ to tracks.yaml
uv run fpv-uploader auth                  # authorize YouTube access
uv run fpv-uploader playlists             # list YouTube playlists
uv run fpv-uploader tui                   # open the ground station
uv run fpv-uploader --debug <cmd>         # full traceback instead of the one-line FpvError message
.venv/bin/python scripts/tui_screenshots.py  # capture the ground station views in docs/
```

Every subcommand takes `--config` (default `config.yaml`, created from `config.example.yaml`). Relative paths in the config resolve against the config file's directory. A relative `--state` path resolves against the current directory. There is no linter configured.

The launchers at the root (`fpv-uploader.cmd`/`.ps1` for Windows, `fpv-uploader.command` for macOS) open the TUI. `.gitattributes` forces CRLF on `.cmd`/`.ps1`; every other file uses LF.

## Architecture

`cli.py` dispatches to modules. Any user-facing failure is raised as `FpvError` (in `errors.py`; some modules subclass it, such as `RenderError`, `SyncError`, `MspError` and `BlackboxError`). The CLI prints the error message and exits with code 1.

**Ground station (`tui/`).** `station.py` runs the CLI backend in workers and applies queued updates in
`Station.tick`. The views only display station state. Config and saved state arrive before the library
scan so device detection and sign-in can start while sources are hashed. Source digests and durations
are cached by device, inode, size and modification time, including across link renames. The card has
a separate revision for changes to the imported-video index. Polling checks the mount during an
import. Import, render and publish can run together, with exclusive render, link and publish access to
each recording. Import handoff follows the imported folders through linking. Use the stub station in
`scripts/tui_screenshots.py` to capture the seven review views.

**Sync scope.** `sync.py` sends what it computed through `JobObserver.sync` (dataclasses in
`sync_trace.py`), only to an observer with `wants_sync`, and without changing any result.
`tui/scope.py` draws these items: optical flow live, then the other scenes in slow motion, paced by
their arrival times. The last five traces stay on their recordings, in memory only.

**`render`, `publish`, and `run` (`pipeline.py`)**
- `sources.scan` lists `videos_dir` in natural-sort order (`PICT2` before `PICT10`). It returns usable sources, notes, folders ready for linking, and errors by path. The CLI uses `sources.discover` to require all folders to be usable before processing.
- A lone video is a plain source.
- A folder holding exactly one video plus `.bbl`/`.bfl` logs is a **flight folder**, which gets the telemetry overlay.
- A folder of videos without logs is processed as plain videos.
- Ambiguous folders (several videos with logs, or logs without a video) abort the run before any processing. For several videos with logs, use `link` to make separate sources.

The CLI and station share `render_source`, `preview_with_thumbnail` and `publish_source`. A job
observer receives stages, progress and messages and checks for cancellation. A stopped render kills
ffmpeg and removes partial output. A verified render gets an atomic sidecar and can get a provisional
thumbnail. `source_status` uses that sidecar and saved upload state to identify a reusable render,
unfinished upload steps or a published source still pending archive. Reuse also requires matching
settings. Before each render, `render` and `run` take the highest soundtrack cursor from local state
and the listed sources' sidecars.

**State/resume semantics matter.** An index is consumed only after an upload succeeds. The state is written atomically after the upload (with the audio cursor), after setting the thumbnail, and after inserting the video at playlist position 0. Both `run` and `publish` resume pending steps. On completion, the source moves to `done/` and the MOV, JPEG, and sidecar are removed.

**Flight numbering is shared across computers.** Before each upload, `pipeline.next_index` takes the highest `{n}` parsed (prefix, case-insensitive) from the target playlist and local records, plus 1, with `start_index` as the floor. `preview_publish` builds an editable title and description from the current templates, playlist titles and local state. `publish_source` accepts a privacy string and an optional preview. It checks the number again, validates the text, and generates a new thumbnail with the final number and saved trim timeline. `render` uses provisional numbers from local state and `start_index`.

**Two render paths in `render.py`**:
- Plain videos: ffmpeg copies the video stream (MJPEG) into a MOV with a new AAC soundtrack built by a crossfade/fade-out filtergraph.
- Flight folders: `OverlayRenderer` (`overlay.py`, Pillow + numpy, Barlow font in `assets/`) generates raw frames and Python pipes them to ffmpeg's stdin. With the `current` style, the frames are opaque RGB 1920×1080 and ffmpeg overlays the scaled 4:3 video on them. With the `osd` style, the frames are only the two side panels in premultiplied RGBA. ffmpeg composites them over a blurred black-and-white mirror of the video edges (`overlay=alpha=premultiplied:format=rgb`, which skips pixels with alpha 0, so the panels never use alpha 0) and stacks the video in the middle. libx264 encodes the result. The output is meant to be deterministic on a given machine.

**Telemetry chain for flight folders**:
- `overlay_osd.py` draws the analog OSD panels from the telemetry prepared by `overlay.py`: pixel glyphs, a pulsing red REC light on the camera of the two attitude views, analog damage and a rolling dark band, all seeded by the frame index.
- `blackbox.py` is a pure-Python Betaflight blackbox decoder. `split_logs` splits a file into logs, and `decode_file` decodes them.
- `flightdata.py` turns the decoded logs into `Flight` arrays. It removes duplicates and uses flash order to group armings by power cycle. Each cycle must independently match the full video in chronological order.
- `sync.py` computes OpenCV optical flow on the video and correlates it with the gyro to find a clock model `t_fc = (1+drift)·t_video + offset`. It runs a global FFT search, then a refinement step, then checks 10 s windows. The thresholds are module constants. Any doubtful sync raises `SyncError`, and no video is produced: never relax this into a silent fallback.
- `trim.py` uses synced throttle and motor RPM to cut idle footage by default. Its timeline maps source frames to the output for video, panels, chapters, and thumbnails.
- `chapters.py` builds the YouTube chapters (one per flight of at least 10 s, and at least 3 chapters in total). They are inserted at `{chapters}` in the description template, or appended at the end.

**`import` (`importer.py` + `msp.py`)**:
1. Finds the DVR SD card (`DCIM/…/PICTxxxx.AVI`) and opens the flight controller over USB serial (MSP v2, VID 0483/PID 5740). `_removable_roots()` checks Windows drive letters or macOS `/Volumes`. Use `--sd` to specify the card or `--no-blackbox` to skip the drone.
2. Checks free space for the selected videos and the used flash, then makes a hidden temporary folder in `videos/`. The CLI selects every video. If any name collides without regard to case, every selected video gets its SD card subfolder name as a prefix and numbers are added where needed to preserve order and uniqueness.
3. Runs a worker for the card and, if the flash has logs, one for the drone. The card worker copies one video at a time and reads each copy back to check its SHA-256. The drone worker checks the flash size, re-reads both ends, and decodes the logs. The CLI keeps both bars on one terminal line. The station displays progress in a lane for each device.
4. After every copy is verified, renames the temporary folder to `flight_<timestamp>/` and deletes only the videos copied in this import. The station and importer use the same flash rule. Every card video must be selected or already have a name and size match in `videos/` or `done/`. The button limits what the importer may erase. With `--keep`, it leaves the originals in place. On macOS, it ejects a mounted card after verification with `--keep` or after deletion otherwise. The drone port closes after all work on it ends.
5. Before the first deletion, a transfer error or Ctrl+C cancels the workers. The importer joins them before removing any incomplete folder. If deletion fails, the verified copies stay in place and the flash keeps its logs.

`run_import` reports device phases, deleted clips and an empty flash. An import failure carries the erase result. A card becomes safe after ejection, and a drone becomes safe once its port closes and no erase is pending. `probe_drone` reads the identity and flash summary in a temporary connection. Opening an occupied port raises `PortBusy`.

**`link` (`link.py`)**:
- `inspect_folder` returns the videos with durations and the usable logs numbered in flash order. It shares the clock reset rule with `flightdata.load_cycles`.
- `apply_links` validates the complete mapping and checks the target folders. It writes the selected raw log bytes in flash order, renames the videos into numbered folders, then archives the full dump in `done/<folder>/`. If a step fails, it reverses the moves. It removes the original folder only when it has no visible entries left.

**YouTube (`youtube.py`)** uses the OAuth desktop flow with `client_secret.json` and `token.json`. The app is in "Testing" mode, so the refresh token expires every 7 days. `authorization` checks saved credentials and can refresh them without opening the browser. The explicit OAuth flow runs through `get_credentials`. Upload progress reports bytes sent and total bytes. The pipeline saves the returned video ID before forwarding the completion update. Tests mock the API.

**Configuration (`config.py`)** uses the same validation for loading a file and editing it with `update_config`. Edits use YAML marks to replace top-level scalar values, including block scalars, and preserve comments and surrounding text. Config and upload state share the atomic write helper.

## Working method

**Claude (Opus) supervises, Codex writes the code.** Codex writes code changes, including tests and fixes found in review. The exception is an edit Claude can finish in a handful of tool calls (a typo, a one-line fix, a constant): Claude makes it directly, then runs the tests. For everything else, Claude scopes the change and writes the brief for Codex. When Codex is done, Claude reads its diff, runs the tests and checks the result against the real use case. If something is wrong, Claude sends it back to Codex with a precise correction brief instead of editing the code itself. Claude does not accept a change it has not reviewed.

To call Codex, write the brief to a file in the scratchpad, then run it non-interactively from the repo root:

```sh
codex exec -m gpt-6.2-sol -s workspace-write -C <repo> -o <scratchpad>/codex-out.md - < <scratchpad>/brief.md
```

The brief states the exact scope, the files to touch, what not to touch, and "do not commit". `-o` saves Codex's final summary to a file.

**On Windows, Codex cannot run the test suite in its sandbox; Claude runs it.** The `workspace-write` sandbox blocks pytest's `tmp_path` (PermissionError, even with `--add-dir` for `%TEMP%` and the uv cache). Only `danger-full-access` would work, and we do not use it. So the brief says "do not run the full test suite", and Claude runs `uv run pytest -q` after every Codex change. Codex may still try a single test file; if it fails on permissions, it must stop and say so instead of looking for a workaround.

**Verify before using.** Check every external API, ffmpeg option or library call against its official docs (or `ffmpeg -h`, or by introspecting the installed package) before using it. Record the non-obvious reason in a comment next to the code, as in `render.py` and `youtube.py`.

**Principles, in priority order:**
- **DRY:** one source of truth for each rule. Before adding a helper, look for an existing one in `media.py`, `config.py`, `console.py` or another module.
- **KISS:** the smallest design that works. No plugins, no abstractions "for later", no new dependency unless it pays for itself.
- **Literate programming:** the code explains *why*. Each module opens with a docstring that tells its approach, as `sync.py` does. Thresholds are named constants with their unit and meaning.

**`/simplify` is mandatory before committing** after any session that changed a substantial amount of code. It is not needed for doc-only changes or small tweaks. `/simplify` applies its fixes on its own. Claude reviews those fixes like any Codex diff.

### Codex models: Sol 6.1 vs Sol 6.2

Pick the model per task. Status as of December 2026, so recheck it when a new version comes out.

| | GPT-6.2 Sol (`gpt-6.2-sol`) | GPT-6.1 Sol |
| --- | --- | --- |
| Official positioning | "Efficient and versatile model for everyday work", built for multistep agentic workflows. OpenAI says it nearly matches 6.2 Astra on merge-ready changes at about 1/5 of the cost. API price: $2 / $10 per MTok. | The previous generation. OpenAI published no direct comparison with 6.2 Sol. |
| Reported strengths | Finds issues across the whole project in one pass. Uses fewer tokens than 6.1: 1.2× to 2.5× fewer depending on the task, on one community benchmark run (DigBench, high effort). Faster without `/fast`. | Questions its own assumptions: when it hits a perceived blocker, it looks for a workaround and gets to a working solution. |
| Reported weaknesses | Stops on a perceived "hard blocker" and asks for more information. Some users report overengineering and loops at the highest effort settings, and slowness at very high effort. | Uses more tokens and needs more attempts to find issues across a project. |

**Default choice: Sol 6.2** for well-scoped implementation, refactoring and test work, which is most tasks here. **Use Sol 6.1** for exploratory work where the hard part is getting past an assumption: undocumented formats (blackbox decoding, MSP), hardware, platform quirks, or a 6.2 run that stopped on a blocker. Because of 6.2's reported tendency to overengineer, the brief should restate KISS and the exact scope.

The weaknesses and the 6.1 strength above come from user anecdotes, not controlled tests. The official claims are only positioning, cost and benchmark scores. Sources: [OpenAI announcement (forum)](https://community.openai.com/t/gpt-6-2-astra-and-sol-are-now-available/1417531), [6.1 vs 6.2 comparison thread](https://community.openai.com/t/comparing-6-1-and-6-2-on-assumptions-blockers-and-problem-solving/1419489).

## Conventions

- **Everything in the program is in English, with no exception:** code, identifiers, comments, docstrings, console output, error messages, CLI help, tests, README, config comments, launchers and YouTube texts. The conversation with the owner can happen in another language; whatever is written into the repo is English.
- Tests generate their media with ffmpeg `lavfi` in `tmp_path` (see `tests/conftest.py`). The video has the same shape as the DVR output (720×576 MJPEG + ADPCM AVI), and the tracks are sine-wave MP3s.
- Never commit `config.yaml`, `state.json`, `client_secret*.json`, `token.json`, `videos/`, `tracks/`, `output/`, `done/`, or any flight data (videos, `.bbl` logs).

## Safety rules (from the owner)

- Never erase the drone's flash or anything on an SD card without explicit approval, and only after a verified copy. `import --keep` erases nothing.
- Never run a real upload (`run`) unless asked; use `render` to test. When testing, pass `--state` pointing to a throwaway file to protect the real `state.json`.
- Commit and push only with the owner's approval.
- Betaflight Configurator must be closed, or the serial port is busy. During a flash erase the drone stops responding for 5–10 s, which is normal.
