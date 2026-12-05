# fpv-uploader

This command-line tool for Windows and macOS replaces the audio in FPV DVR videos with tracks from `tracks/`.\
It numbers flights and publishes the videos to YouTube.\
Each new video goes at the top of the configured playlist, "Tiny Whoop Sessions" for this project.

## Windows installation

1. Install uv and FFmpeg.

   ```powershell
   winget install --id astral-sh.uv -e
   winget install --id Gyan.FFmpeg -e
   ```

   uv automatically installs a compatible version of Python (3.12 or later) if needed.
   To install Python separately, run `winget install --id Python.Python.3.12 -e`.

2. In a new terminal, check FFmpeg with `ffmpeg -version`.
   If FFmpeg or ffprobe is missing from `PATH`, set `ffmpeg_path` or `ffprobe_path` to the path
   of its executable in the configuration file you create in the next step.

3. From the repository root, install the dependencies and create the local configuration.

   ```powershell
   uv sync
   copy config.example.yaml config.yaml
   ```

## macOS installation

1. Install uv and FFmpeg with Homebrew.

   ```sh
   brew install uv ffmpeg
   ```

   uv automatically installs a compatible version of Python (3.12 or later) if needed.

2. In a new terminal, check FFmpeg with `ffmpeg -version`.
   If FFmpeg or ffprobe is missing from `PATH`, set `ffmpeg_path` or `ffprobe_path` to the path
   of its executable in the configuration file you create in the next step.

3. From the repository root, install the dependencies and create the local configuration.

   ```sh
   uv sync
   cp config.example.yaml config.yaml
   ```

## Usage

**Interactive menu.** Double-click `fpv-uploader.command` on macOS or `fpv-uploader.cmd` on
Windows, run `.\fpv-uploader.ps1` from PowerShell, or run `uv run fpv-uploader tui` from a
terminal to import flights, publish videos, and access tools. macOS Terminal.app renders the
menu with 256 colors, and it looks better in iTerm2 or Ghostty.

Put source videos in `videos/` and tracks from the YouTube Audio Library in `tracks/`.
To publish videos, set `playlist_id` and set up YouTube access.

Double-click **`upload.cmd`** on Windows (the window stays open when it finishes), or run `.\upload.ps1`
from PowerShell. On macOS, double-click **`upload.command`** in Finder, or run `./upload.command`
from Terminal. These run `uv run fpv-uploader run` from the project folder and accept the same
options (`--dry-run`, `--unlisted`, `--state …`).

**`import.cmd`** (Windows) / **`import.command`** (macOS) runs `fpv-uploader import`
(with options `--keep`, `--port`, and `--sd`).
**`import-upload.cmd`** (Windows) / **`import-upload.command`** (macOS) runs both commands.
It imports the flight, tells you when you can unplug the drone,
and waits for you to press Enter before editing and uploading. Options such as `--unlisted` apply to the upload.
If the import fails, nothing is uploaded.

The macOS import and upload launchers keep the Terminal window open until you press Enter, whether the command succeeds or fails.

| Command | What it does |
| --- | --- |
| `uv run fpv-uploader run --dry-run` | Renders MOV files in `output/` and shows the title, duration, tracks, and description. It makes no calls to YouTube, leaves the sources in place, and writes no state file. |
| `uv run fpv-uploader run` | Renders and publishes the videos as public, then adds them to the playlist. |
| `uv run fpv-uploader run --unlisted --state test_state.json` | Publishes videos as unlisted and uses a separate state file. Moves processed sources to `done/`. |
| `uv run fpv-uploader import` | Downloads the blackbox logs from the USB-connected drone and copies the video from the DVR's SD card to a new `videos/flight_<timestamp>` folder. It verifies both copies, then deletes the video from the SD card and erases the drone's blackbox flash. `--keep` preserves both originals. Override auto-detection with `--port COM4` / `--port /dev/cu.usbmodem…` and `--sd F:\` / `--sd /Volumes/<name>` (Windows / macOS). |
| `uv run fpv-uploader tracks sync` | Adds new tracks to `tracks.yaml` and preserves existing entries. |
| `uv run fpv-uploader auth` | Authorizes or renews YouTube access as needed and shows the connected channel. |
| `uv run fpv-uploader playlists` | Lists the account's playlists with their IDs, titles, visibility, and video counts. |

## How it works

- **Sources.** The tool processes standalone videos in `videos/` as they are. A folder with **one** video and blackbox logs (`.bbl`, `.bfl`) is a flight folder. The tool adds telemetry panels to its video. It processes videos from folders without logs as usual. A folder with logs and either multiple videos or no video stops the run before any processing.
- **Flight folders.** The tool decodes the blackbox logs and skips duplicates such as `btfl_all.bbl`. The logs must come from a single drone power-on. The tool synchronizes the video automatically by comparing image motion with the gyroscope readings. It searches all possible offsets (the video may have started before or after the drone powered on) and accounts for clock drift, then verifies the alignment in 10-second windows. If the alignment is ambiguous or inconsistent, the tool stops with an error before producing the video. It re-encodes the video as 1920×1080 H.264 with libx264 for reproducible output. The 4:3 video goes in the center, with the sticks and POWER and SIGNAL graphs on the left. The 3D drone, rotation rate, load factor, and motor speeds go on the right. The tool adds YouTube chapters (one per flight of at least 10 seconds, with a minimum of three chapters) at `{chapters}` or at the end of the description. After publishing, it moves the entire flight folder to `done/`.
- **Order.** Videos are sorted naturally by filename, ignoring case and dates. For example, `PICT2.AVI` comes before `PICT10.AVI`.
- **Numbering.** Before each upload, the tool checks all playlist titles that match `title_template` so computers share the same numbering. It adds one to the highest number in the playlist or local upload records (which cover pending playlist additions), with `start_index` as the minimum.
- **Soundtrack.** `random` picks tracks at random and avoids immediate repeats when more than one track is available. `loop` follows the order in `tracks.yaml` and uses the saved cursor to resume at the next track. The edit crossfades between tracks and fades out at the end. FFmpeg copies the video stream without re-encoding into a MOV with a default aspect ratio of 4:3 and encodes the new soundtrack as AAC.
- **Playlist and processed files.** Position `0` puts the video at the top when the playlist sort order is **Manual**. After adding the video to the playlist, the tool moves the source to `done/` and deletes the working MOV. If the name already exists in `done/`, the tool adds a suffix such as ` (1)`.
- **Resuming after an interruption.** The state file identifies each source by its SHA-256 hash and records the YouTube video ID as soon as the upload succeeds. On the next run, the tool resumes adding the video to the playlist if that step is pending. If the playlist addition is already recorded, it just moves the source. If the run is interrupted after YouTube receives the file but before it responds, the next run may upload a duplicate.
- **Files ignored by Git.** `config.yaml`, `client_secret*.json`, `token.json`, `state.json`, `*_state.json`, `videos/`, `tracks/`, `output/`, `done/`, `.venv/`, `__pycache__/`, `*.pyc`, `.pytest_cache/`, and `pytest-cache-files-*/`.

## Configuration

Relative paths in `config.yaml` are resolved from the folder containing that file.
A relative path passed to `--state` is resolved from the current working directory.

| Key | Value in `config.example.yaml` | Purpose |
| --- | --- | --- |
| `videos_dir` | `videos` | Folder containing source videos. |
| `video_extensions` | `[".avi"]` | File extensions to process, matched case-insensitively. |
| `tracks_dir` | `tracks` | Folder containing audio files. |
| `tracks_file` | `tracks.yaml` | File listing tracks and their licenses. |
| `output_dir` | `output` | Folder for rendered MOV files. |
| `done_dir` | `done` | Folder for processed sources. |
| `state_file` | `state.json` | State file. Use `--state` to override it. |
| `start_index` | `25` | First flight number when the playlist and local state have no numbered videos. |
| `title_template` | `"Air75II - Flight #{n}"` | Title template, with `{n}` for the flight number. |
| `description_template` | `Music:` followed by `{tracklist}` on the next line | Description template, with `{tracklist}` and optional `{n}` and `{chapters}`. |
| `tracklist_line` | `"- {title} — {artist}"` | Template for one line of the track list. |
| `chapters_heading` | `"Chapters:"` | Heading above the chapters. Leave it empty to omit the heading. |
| `chapter_intro` | `"Intro"` | Chapter at 0:00 when the first flight starts after 10 seconds. |
| `chapter_template` | `"Flight {k}"` | Flight chapter title, with `{k}` for its number. |
| `audio_mode` | `random` | Select tracks at random (`random`) or in a loop (`loop`). |
| `crossfade_seconds` | `5` | Crossfade duration in seconds. At `0`, the tracks are joined directly. |
| `fade_out_seconds` | `3` | Fade-out duration in seconds, capped at half the video length. |
| `audio_bitrate` | `192k` | AAC audio bitrate. |
| `aspect` | `"4:3"` | MOV aspect ratio. |
| `playlist_id` | `null` | Target playlist ID, required for publishing. |
| `category_id` | `"22"` | YouTube category ID. |
| `notify_subscribers` | `true` | Asks YouTube to notify subscribers. |
| `made_for_kids` | `false` | Indicates whether the video is made for kids. |
| `client_secret_file` | `client_secret.json` | OAuth client credentials file. |
| `token_file` | `token.json` | Saved OAuth token file. |
| `ffmpeg_path` | `null` | Fallback path if `ffmpeg` is missing from `PATH`. |
| `ffprobe_path` | `null` | Fallback path if `ffprobe` is missing from `PATH`. |

## YouTube API setup

Complete this one-time setup in the [Google Cloud Console](https://console.cloud.google.com). These steps use the screens from November 2026.

1. **Project and API.** Create a project at <https://console.cloud.google.com/projectcreate>. With a personal Gmail
   account, select **No organization**. Enable **YouTube Data API v3** in the API Library
   (<https://console.cloud.google.com/apis/library>), then confirm that it appears at
   <https://console.cloud.google.com/apis/enabled>.
   - A deleted project stays pending deletion for 30 days and still counts toward your project quota.
     To restore it, go to **Manage resources** › **Resources pending deletion** › **Restore**.
     Services may take a while to work again after you restore a project.
2. **Consent screen.** Open **Google Auth platform › Branding** (**Get Started**). Fill in **App name**
   and **User support email**, select the **External** audience (**Internal** requires a Workspace organization),
   enter a contact email address, and accept the User Data Policy. Then go to **Audience** › **Test users**
   and add the channel's Gmail account. The status stays **Testing**.
   - **Personal** mode is available only for new projects created with the Personal setup wizard. Tokens
     do not expire and the unverified app screen does not appear. This choice is permanent.
3. **OAuth client.** In **Google Auth platform › Clients** › **Create Client**, select **Desktop app**.
   **Download the JSON right away.** You can download the secret only when you create it. To get a new secret later,
   use **Add Secret**. Save the JSON as `client_secret.json` in the repository root. Git ignores this file.
4. **First authorization.** Run `uv run fpv-uploader auth`. In the browser, choose the channel's account
   and continue past the **Google hasn't verified this app** screen for your own app. The tool saves the token in
   `token.json`, which Git also ignores.
5. **Playlist.** Run `uv run fpv-uploader playlists`, then copy the "Tiny Whoop Sessions" ID into
   `playlist_id` in `config.yaml`. Set the playlist sort order to **Manual** in YouTube Studio.
6. **Testing mode.** The app stays in **Testing**. The refresh token expires seven days after each authorization.
   The tool detects the expiration, reopens the browser to authorize access again, and continues.

## Troubleshooting

- **Expired token.** If the refresh fails at startup, the tool automatically opens the browser to authorize access again. In OAuth **Testing** mode, the refresh token expires after seven days. If the error occurs during an upload, run the command again. [Google OAuth documentation](https://developers.google.com/identity/protocols/oauth2#expiration)
- **`manualSortRequired`.** Set the playlist sort order to **Manual**, then run the command again with the same state file.
- **Missing track entry or incorrect license.** Run `uv run fpv-uploader tracks sync` to add missing entries. For an existing entry, check where the track came from and correct `tracks.yaml` if the track has the `youtube-audio-library` license.
- **YouTube quota.** The default quota is 100 uploads per day per API project. If you reach it, wait for the quota to reset. [YouTube API quotas](https://developers.google.com/youtube/data/determine_quota_cost)
