# fpv-uploader

Turn FPV DVR recordings into YouTube videos, on Windows and macOS.

![Telemetry overlay](docs/overlay.jpg)

## What it does

1. **Import.** Copy the videos from the DVR SD card and the blackbox logs from the drone at the same time. Verify all copies. Then erase the originals.
2. **Render.** Replace the DVR audio with music. If the flight has blackbox logs, add telemetry panels around the video.
3. **Publish.** Upload the video to YouTube, give it the next flight number and put it at the top of a playlist.

You can do all three steps from the ground station. You can also do each step alone. For example, import and render to get the telemetry video without YouTube.

## Install

| Step | Windows | macOS |
| --- | --- | --- |
| 1. Install uv and FFmpeg. | `winget install --id astral-sh.uv -e`<br>`winget install --id Gyan.FFmpeg -e` | `brew install uv ffmpeg` |
| 2. Open a new terminal. Check FFmpeg. | `ffmpeg -version` | `ffmpeg -version` |
| 3. In the repository folder, install the dependencies. | `uv sync` | `uv sync` |
| 4. Create the configuration. | `copy config.example.yaml config.yaml` | `cp config.example.yaml config.yaml` |

uv installs Python 3.12 or later if necessary.
If `ffmpeg` or `ffprobe` is not on `PATH`, set `ffmpeg_path` and `ffprobe_path` in `config.yaml`.

Before the first video, do these steps one time:

1. Put music files in `tracks/`, for example from the YouTube Audio Library.
2. To publish, do the [YouTube setup](#youtube-setup).

## Open the ground station

- Windows: double-click `fpv-uploader.cmd`.
- macOS: double-click `fpv-uploader.command`.
- Terminal: run `uv run fpv-uploader tui`.

Use the mouse or press **I**, **R** or **P** to go to Import, Render or Publish.
Press **G** to run the action shown at the bottom of the screen. Press **L** to see job messages.
Press **?** for more keys and **Ctrl+Q** to quit.

### Import

Connect the drone by USB and insert the DVR card. Close Betaflight Configurator if the port is in use.
The three indicators use **○** for unavailable, **●** for idle and **◆** for busy or waiting for ejection.
Do not unplug a busy device. Eject a mounted card through the operating system before removing it.

The station selects new clips. If there are several, click a row or press **Space** to toggle it.
Use **Ctrl+A** to toggle all. Without blackbox data, the station imports video only.
**Erase after verify** sets the saved default. The button lists what will be erased.
All copies must pass verification. The drone keeps its flash if you leave new clips on the card.
You can cancel before erasing starts. The station starts rendering automatically unless you clear **Render on import** in Render.

### Auto

**Auto is off on launch. Turning it on authorizes verified erasure and public YouTube uploads
for this session.** Choose the account and playlist in Publish and enable telemetry in Render first.
Click **Auto** or press **A**. When the card holds exactly one new video and the drone has blackbox data,
the station copies and verifies both, erases the originals even if manual erase is off, synchronizes,
renders and publishes that flight. It then waits for the next flight. Other queued videos stay untouched.

Turning Auto off prevents the next upload. An upload in progress continues until you stop it with **Escape**.
An error turns Auto off so you can inspect the log and retry manually.

### Link and render

If a folder contains several clips and a blackbox dump, open **Link logs**. Select a log or a
power-cycle row and press the number of the clip. Click or press **Space** to cycle through clips.
If one flight is split into two clips, press **B** to give its log to all clips.
Use **X** to unassign logs and **U** to undo. Confirm the names of clips that will have no logs.

Set the default telemetry style (OSD, Classic or Off) and idle trimming in Render.
Only unfinished recordings appear here. Flight dates and times come from the import folder.
When several clips share the same timestamp, the suffix identifies the clip.

The station follows sync automatically, then shows video samples between two columns of live
telemetry. The picture comes from the source at the corresponding time after cuts. Video-only
stream copies show the picture without telemetry. Press **V** to replay a recent sync. Press **Escape** to stop a render.

### Publish

Sign in and select a playlist in Publish. Select a row to check its thumbnail, title, description
and visibility. **Render again** regenerates a recording before upload.

**G** or the publish button sends **all ready videos** in sequence with their individual visibility
settings, including public videos. Check the count and visibility before pressing it.
The station refreshes the flight number for each upload. If an edited flight number changes,
review the edits before continuing. A failure stops the queue. Retry to finish pending steps,
including thumbnails and playlist additions. After publication, **O** opens the latest upload.

Published flights disappear from both queues. The original files still move to `done/`.

## Sources

The tool processes the content of `videos/` in natural order: `PICT2.AVI` comes before `PICT10.AVI`.

| Content of `videos/` | Result |
| --- | --- |
| A video file | Music only. |
| A folder with one video and `.bbl` or `.bfl` logs (a *flight folder*) | Music and telemetry overlay. |
| A folder with videos and no logs | Each video gets music only. |
| A folder with logs and several videos | The tool stops. Link the logs to the videos first. |
| A folder with logs and no video | The tool stops before it processes anything. |

After the upload, the tool moves each source (or the full flight folder) to `done/`.

## Import from the SD card

The tool checks that there is enough free space for all the videos and the used blackbox flash before copying. It puts the videos in one flight folder. If file names collide, the tool adds the SD card subfolder name to every video name and adds numeric prefixes when needed to preserve the card's order and keep the names unique.

Set `import_erase: false` to keep originals by default. Use `fpv-uploader import --keep` to keep them for one import. On macOS, the tool ejects a mounted card when it no longer needs it. With `--keep`, this can happen while the drone is still connected and the log download is in progress.

Use `fpv-uploader import --no-blackbox` to import videos without the drone. Add `--keep` to keep the videos on the card.

## Link blackbox logs to videos

If a flight folder has several videos and one blackbox dump, specify which logs go with each video.

1. Run `fpv-uploader link FOLDER`. Use a folder name from `videos/` or a path to the folder. The command lists video durations and numbers the usable logs in flash order. It shows each log's power cycle, duration, and maximum throttle when available.
2. Run `fpv-uploader link FOLDER PICT0001=1-3 PICT0002=4,6 PICT0003=none` with your own video names and log numbers. Include every video. Use the full file name or omit the extension. Letter case does not matter. Use `none` for a video without logs. If the DVR splits a recording, you can use the same log number for more than one video.
3. Check the result. The tool moves the videos to `videos/<folder>_1/`, `videos/<folder>_2/`, and so on, in video order. It writes the selected logs in flash order, moves the complete dump to `done/<folder>/`, and lists any logs that you did not assign.

## Telemetry overlay

The output is 1920×1080 H.264. The 4:3 video is in the center.
The left side shows STICKS, POWER (current and voltage) and SIGNAL (RSSI in dBm).
The right side shows ATTITUDE (the drone from behind and from the side), ROLL, PITCH, ROTATION (°/s), G-FORCE and MOTORS (RPM).
ROTATION and G-FORCE also show their peak value in small grey digits.

By default (`overlay_style: osd`), the panels look like an analog Betaflight on-screen display.
The panel background is a dark, blurred, black-and-white mirror of the video edges. A slow dark band moves down the panels, as on an old screen.
A red light pulses on the camera of the drone in the two ATTITUDE views to show that the camera records.
Set `overlay_style: current` for the previous flat panels with a 3D drone.

The tool synchronizes the video with the blackbox logs automatically. It compares the image motion with the gyro data.
If the drone restarts during a recording, keep the complete blackbox flash dump in the flight folder.
The tool uses the order of the logs to detect clock resets. It checks each power cycle against the full video.
All cycles must match in order. The tool skips a power cycle only if the clock of another cycle proves that it is not in the video:
- Its first arming must be after the end of the video.
- It does not match, and the drone restarted after it but before the start of the video.

A short cycle with too little movement can prevent the render.
If the synchronization is not certain, the tool stops with an error and makes no video. It never guesses.
See the [synchronization review](docs/synchronization.md) for test results and how to check past flights.

### Idle phases

By default, the tool uses the blackbox data to cut idle phases from flight folders. It cuts time on the ground, crash flips and short failed takeoffs.
It keeps long dives with the throttle at zero. Between two powered phases of an arming, it cuts only if the gyro shows that the drone is still.
It keeps 2 seconds after each flying phase to show the landing or crash. The next part starts 1.5 seconds before takeoff.
The cuts are immediate. The music continues across each cut.
If a log ends early, the tool keeps the video from that arming to the next arming or the end of the video.
If the tool finds no flight, it keeps the full video.

Set `trim_idle: false` in `config.yaml` to always keep idle phases. Use `--no-trim` on `run` or `render` to keep them for one run.

For a flight folder, the YouTube description gets one chapter for each flight that lasts at least 10 seconds in the output.
YouTube requires 3 chapters or more. With fewer, the tool adds no chapters.

## Flight numbers and playlist

The video title comes from `title_template`, for example `Air75II - Flight #{n}`.
Before each upload, the tool reads the titles in the playlist and in the local state file. It uses the highest number plus 1.
Thus two computers that publish to the same playlist share the same numbers.
**Render only** does not read the playlist, so its numbers are provisional.

The new video goes to position 0 of the playlist. Set the playlist sort order to **Manual** in YouTube Studio.

## Thumbnails

Each new upload gets a 1280×720 JPEG thumbnail. The tool uses motion and sharpness to select a frame, then adds the playlist name, the flight number, and a wireframe drone in the analog OSD style.
`render` writes the JPEG next to the rendered video and prints its path.

Set `thumbnail_title` in `config.yaml` to change the playlist name shown on the thumbnail. The default is `Tiny Whoop Sessions`.
The tool uses uppercase and fits whole words into up to 2 lines of 10 characters each. The OSD font supports letters A–Z, digits, spaces, and `. - + / ° % :`.

Setting the thumbnail costs 50 YouTube Data API quota units per upload. The default quota is 10,000 units per day.
YouTube can require a [verified channel](https://www.youtube.com/verify) for custom thumbnails.

## Resume after an interruption

After a render passes its checks, the tool saves a JSON file next to the MOV in `output/`. Keep both files to reuse the render. `publish` uploads ready renders. `run` reuses ready renders and renders the other sources. If the source or render settings change, run `render` again or use `run`.

The terminal shows an upload progress bar with bytes sent, transfer speed, and estimated time remaining. Redirected output shows percentage updates.

The tool makes a new thumbnail from the source with the final flight number before each upload.
The state file (`state.json`) records each source by its SHA-256 hash.
If an upload fails before the tool saves it in the state file, use `publish` or `run` to retry with the same render. If YouTube received the file before the interruption, the retry can upload a duplicate.
After the tool saves the upload, `publish` and `run` finish any pending thumbnail upload, playlist addition, or move to `done/`. The tool then deletes the MOV, JPEG, and JSON files from `output/`.

## Configuration

Each key in `config.example.yaml` has a comment that tells its purpose.
Relative paths in `config.yaml` start from the folder of that file.

## YouTube setup

Do these steps one time, in the [Google Cloud Console](https://console.cloud.google.com).

1. **Create a project.** Go to <https://console.cloud.google.com/projectcreate>. With a personal Gmail account, select **No organization**.
2. **Enable the API.** In the [API Library](https://console.cloud.google.com/apis/library), enable **YouTube Data API v3**.
3. **Configure the consent screen.** Open **Google Auth platform › Branding** and click **Get Started**. Enter the app name and your email. Select the **External** audience.
4. **Add a test user.** In **Audience › Test users**, add the Gmail account of the channel. Keep the status **Testing**.
5. **Create the OAuth client.** In **Clients › Create Client**, select **Desktop app**. Download the JSON file immediately: Google shows the secret only one time. Save it as `client_secret.json` in the repository folder.
6. **Authorize.** In Publish, select **Sign in to YouTube**. In the browser, select the channel account. On the **Google hasn't verified this app** screen, continue.
7. **Select the playlist.** Select **Tools › List playlists**. Copy the playlist ID into `playlist_id` in `config.yaml`.

In **Testing** status, the authorization expires after 7 days. The tool then opens the browser again. Authorize again and the task continues.

## Troubleshooting

| Problem | Solution |
| --- | --- |
| The browser opens during a task. | The 7-day authorization expired. Authorize again. If the error occurs during an upload, start the task again. |
| `manualSortRequired` | Set the playlist sort order to **Manual**. Start the task again. |
| A track has no entry in `tracks.yaml`. | Select **Tools › Sync tracks**. |
| The YouTube quota is exceeded. | Wait for the daily reset. The default upload limit is 100 uploads per day for each API project. See [YouTube API quotas](https://developers.google.com/youtube/data/determine_quota_cost). |
| The synchronization fails. | Make sure that the video and the logs come from the same flight session. |
| The drone or the SD card is not detected. | Close Betaflight Configurator and check the connection. The station checks again automatically. If it still fails, use `--port` or `--sd` on the command line. |

## Command line

You can also run the commands below in a terminal with `uv run fpv-uploader <command>`.

| Command | Action |
| --- | --- |
| `import --keep` | Import, keep originals |
| `import` | Import using the erase setting in the configuration. |
| `import --no-blackbox` | Import the videos without the drone. |
| `link FOLDER [VIDEO=LOGS ...]` | List or link the logs for a folder. |
| `render` | Render missing videos without uploading. |
| `publish` | Publish finished renders and resume pending steps. |
| `run --unlisted` | Publish unlisted. Render as needed. |
| `run` | Publish public. Render as needed. |
| `tracks sync` | Sync tracks |
| `auth` | YouTube authorization |
| `playlists` | List playlists |
| `tui` | Opens the ground station. |

Options:

- `--config FILE` selects a configuration file. The default is `config.yaml`.
- `--state FILE` (on `render`, `publish`, and `run`) selects a different state file. Use it for tests.
- `--force` (on `render`) renders the sources again and selects the soundtrack again.
- `--unlisted` (on `publish` and `run`) uploads videos as unlisted. The default is public.
- `--no-trim` keeps idle phases in flight folders. Use it on `publish` if you used it on `render`.
- `--port` and `--sd` (on `import`) set the drone serial port and the SD card folder. Examples: `--port COM4 --sd F:\` on Windows, `--port /dev/cu.usbmodem1 --sd /Volumes/DVR` on macOS.
- `--debug` shows the full error traceback.

Git ignores `config.yaml`, `state.json`, the credentials and the media folders. Do not add them.

## About this project

This is a personal project. It was tested only with blackbox logs from a BetaFPV Air75 II and videos from an Eachine EV800D DVR.
Other flight controllers, DVRs and video formats can need changes.
Contributions are welcome.

License: [MIT](LICENSE). The Barlow font in `src/fpv_uploader/assets/` has its own license (SIL Open Font License).
