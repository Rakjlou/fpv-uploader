# fpv-uploader

Turn FPV DVR recordings into YouTube videos, on Windows and macOS.

![Telemetry overlay](docs/overlay.jpg)

## What it does

1. **Import.** Copy the videos from the DVR SD card and the blackbox logs from the drone at the same time. Verify all copies. Then erase the originals.
2. **Render.** Replace the DVR audio with music. If the flight has blackbox logs, add telemetry panels around the video.
3. **Publish.** Upload the video to YouTube, give it the next flight number and put it at the top of a playlist.

You do all three steps from one menu. You can also do each step alone. For example, import and render to get the telemetry video without YouTube.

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

## Open the menu

- Windows: double-click `fpv-uploader.cmd`.
- macOS: double-click `fpv-uploader.command`.
- Terminal: run `uv run fpv-uploader tui`.

![Home screen](docs/tui-home.svg)

The home screen shows the status:

| Line | Meaning |
| --- | --- |
| Config | The configuration file. If it has an error, the menus are disabled. |
| Drone | `detected` if the flight controller is connected by USB. |
| SD card | The DVR card and the number of videos on it. |
| Videos to publish | The number of videos and flight folders in `videos/`. |
| YouTube | `authorized`, or `not authorized` (the browser opens at the first upload). |

Press **R** to refresh the status after you connect the drone or the card. Press **Ctrl+Q** to quit.
On macOS, the menu looks better in iTerm2 or Ghostty than in Terminal.app.

## Menus

| Menu | Item | Result |
| --- | --- | --- |
| Import | Import, keep originals | Creates `videos/flight_<timestamp>/` with all DVR videos and the blackbox logs. Erases nothing. |
| Import | Import and erase | Copies and verifies the videos and logs, then deletes the copied videos and erases the flash if it has logs. Asks for confirmation. |
| Publish | Render only (no upload) | Renders the videos from `videos/` to `output/`. Does not upload and does not move the sources. |
| Publish | Publish unlisted | Renders, uploads as unlisted, adds to the playlist and moves the sources to `done/`. |
| Publish | Publish public | Same, but uploads as public. Asks for confirmation. |
| Tools | Sync tracks | Adds the new files in `tracks/` to `tracks.yaml`. |
| Tools | YouTube authorization | Authorizes YouTube access and shows the channel name. |
| Tools | List playlists | Shows your playlists and their IDs. |

## A typical session

1. Connect the drone by USB. Put the DVR SD card in the computer.
2. Close Betaflight Configurator. Otherwise the serial port is busy.
3. Open the menu. Make sure that **Drone** and **SD card** are detected. If not, press **R**.
4. Select **Import › Import and erase**. Disconnect the drone when you see *Drone: safe to unplug*. Remove the card when you see *SD card: safe to remove*. If the tool tells you to eject the card, eject it in the operating system first.
5. If the import has several videos and blackbox logs, use the [link command](#link-blackbox-logs-to-videos) before you publish.
6. Select **Publish now**, then **Publish public** or **Publish unlisted**.

The task screen shows the progress. A flight folder takes some minutes: the tool synchronizes the video, then renders each frame.

![Render task](docs/tui-render.svg)

To stop a task, press **Escape** or select **Stop**. You can start the task again later. It skips the videos that are already published. You cannot stop an import.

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

The tool checks that there is enough free space for all the videos and the used blackbox flash before copying. It puts the videos in one flight folder. If file names collide, the tool adds the SD card subfolder name to every video name to preserve the card's order.

Use `fpv-uploader import --keep` to keep the originals. On macOS, the tool ejects a mounted card when it no longer needs it. With `--keep`, this can happen while the drone is still connected and the log download is in progress.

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
All cycles must match in order. A short cycle with too little movement can prevent the render.
If the synchronization is not certain, the tool stops with an error and makes no video. It never guesses.
See the [synchronization review](docs/synchronization.md) for test results and how to check past flights.

### Idle phases

By default, the tool uses the blackbox data to cut idle phases from flight folders. It cuts time on the ground, crash flips and short failed takeoffs.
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
6. **Authorize.** In the menu, select **Tools › YouTube authorization**. In the browser, select the channel account. On the **Google hasn't verified this app** screen, continue.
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
| The drone or the SD card is not detected. | Close Betaflight Configurator. Press **R**. If it still fails, use the command line with `--port` and `--sd`. |

## Command line

Each menu item runs a command. You can run the same commands in a terminal with `uv run fpv-uploader <command>`.

| Command | Menu item or action |
| --- | --- |
| `import --keep` | Import, keep originals |
| `import` | Import and erase |
| `import --no-blackbox` | Import the videos without the drone. |
| `link FOLDER [VIDEO=LOGS ...]` | List or link the logs for a folder. |
| `render` | Render missing videos without uploading. |
| `publish` | Publish finished renders (command line only). |
| `run --unlisted` | Publish unlisted. Render as needed. |
| `run` | Publish public. Render as needed. |
| `tracks sync` | Sync tracks |
| `auth` | YouTube authorization |
| `playlists` | List playlists |
| `tui` | Opens the menu. |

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
