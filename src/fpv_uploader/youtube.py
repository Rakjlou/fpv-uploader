"""Authorize access to YouTube and manage videos, thumbnails and playlists."""

import json
import os
import random
import tempfile
import time
from collections.abc import Callable, Iterator
from http.client import HTTPException
from pathlib import Path
from typing import Any, Literal

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest, MediaFileUpload
from oauthlib.oauth2 import OAuth2Error

from .config import Config
from .console import ProgressFn
from .errors import FpvError


# playlistItems.insert requires the youtube scope because youtube.upload does not cover it.
# The youtube scope also covers videos.insert, thumbnails.set and playlists.list.
SCOPES = ["https://www.googleapis.com/auth/youtube"]
_REAUTHORIZE = "YouTube authorization expired or was revoked. Run the command again to reauthorize in the browser."
_REOPEN_BROWSER = "YouTube authorization expired or was revoked. Reopening the browser to reauthorize."
_TRANSIENT_HTTP = (500, 502, 503, 504)
_NETWORK_ERRORS = (httplib2.HttpLib2Error, OSError, HTTPException)
_UPLOAD_ATTEMPTS = 10
_WRITE_ATTEMPTS = 3


class AuthorizationNeeded(FpvError):
    """Saved credentials require a new browser sign-in."""


class UploadError(FpvError):
    """Uploading a video to YouTube failed."""


def _load_credentials(path: Path, notice: Callable[[str], None] | None) -> Credentials | None:
    try:
        token = json.loads(path.read_text(encoding="utf-8"))
        scopes = token.get("scopes") if isinstance(token, dict) else None
        if isinstance(scopes, str):
            scopes = scopes.split()
        # Google's loader replaces the stored scopes with the scopes passed to it.
        if isinstance(scopes, list) and all(scope in scopes for scope in SCOPES):
            return Credentials.from_authorized_user_file(str(path), SCOPES)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        pass

    if notice is not None:
        notice(_REOPEN_BROWSER)
    return None


def _save_credentials(path: Path, creds: Credentials) -> None:
    temp_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
        ) as output:
            temp_path = Path(output.name)
            output.write(creds.to_json())
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_path, path)
        temp_path = None
    except OSError as exc:
        raise FpvError(f"Cannot save YouTube authorization to {path} ({exc}).") from exc
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _saved_credentials(cfg: Config, notice: Callable[[str], None] | None = None) -> Credentials | None:
    creds = _load_credentials(cfg.token_file, notice)
    if creds is not None:
        if creds.valid:
            return creds
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError as exc:
                if exc.retryable:
                    raise FpvError(f"Cannot reach the YouTube authorization service ({exc}).") from exc
                if notice is not None:
                    notice(_REOPEN_BROWSER)
            except (TransportError, OSError) as exc:
                raise FpvError(f"Cannot reach the YouTube authorization service ({exc}).") from exc
            else:
                _save_credentials(cfg.token_file, creds)
                return creds
    return None


def authorization(cfg: Config) -> Literal["ready", "authorization needed", "client secret missing"]:
    """Check saved authorization, refreshing it if needed, without starting the browser flow."""
    if _saved_credentials(cfg) is not None:
        return "ready"
    try:
        return "authorization needed" if cfg.client_secret_file.is_file() else "client secret missing"
    except OSError as exc:
        raise FpvError(f"Cannot check OAuth client configuration file {cfg.client_secret_file} ({exc}).") from exc


def get_credentials(cfg: Config) -> Credentials:
    creds = _saved_credentials(cfg, print)
    if creds is not None:
        return creds
    secret = cfg.client_secret_file
    readme = 'See "YouTube API setup" in the README.'
    try:
        if not secret.is_file():
            raise FileNotFoundError(secret)
        flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    except FileNotFoundError as exc:
        raise FpvError(f"OAuth client configuration file missing ({secret}). {readme}") from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise FpvError(f"OAuth client configuration file unreadable or invalid ({secret}). {readme}") from exc
    try:
        creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    except (OAuth2Error, OSError, ValueError, Warning) as exc:
        raise FpvError(f"YouTube authorization failed ({exc}).") from exc
    _save_credentials(cfg.token_file, creds)
    return creds


def _http_reason(error: HttpError) -> str:
    try:
        reason = json.loads(error.content)["error"]["errors"][0]["reason"]
        if isinstance(reason, str) and reason:
            return reason
    except (ValueError, KeyError, IndexError, TypeError):
        pass
    return error.reason or "unknown reason"


def _http_message(error: HttpError) -> str:
    return f"HTTP {error.status_code} ({_http_reason(error)})"


def _execute_read(request: HttpRequest, action: str) -> dict[str, Any]:
    try:
        return request.execute()
    except HttpError as exc:
        raise FpvError(f"{action} failed on YouTube ({_http_message(exc)}).") from exc
    except RefreshError as exc:
        raise FpvError(_REAUTHORIZE) from exc
    except (*_NETWORK_ERRORS, TransportError) as exc:
        raise FpvError(f"{action} failed on YouTube ({exc}).") from exc


def _paged_items(make_request: Callable[[str | None], HttpRequest], action: str) -> Iterator[dict[str, Any]]:
    page_token = None
    while True:
        page = _execute_read(make_request(page_token), action)
        yield from page.get("items", [])
        page_token = page.get("nextPageToken")
        if not page_token:
            return


class YouTubeClient:
    def __init__(self, service: Any, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._service = service
        self._sleep = sleep

    def _execute_write(self, request: HttpRequest, action: str) -> dict[str, Any]:
        attempt = 1
        while True:
            try:
                return request.execute()
            except HttpError as exc:
                if exc.status_code not in _TRANSIENT_HTTP or attempt == _WRITE_ATTEMPTS:
                    raise
                self._sleep(random.random() * 2**attempt)
                attempt += 1
            except RefreshError as exc:
                raise FpvError(_REAUTHORIZE) from exc
            except (*_NETWORK_ERRORS, TransportError) as exc:
                raise FpvError(f"{action} ({exc}).") from exc

    def upload(
        self,
        path: Path,
        title: str,
        description: str,
        privacy: str,
        cfg: Config,
        progress: ProgressFn | None = None,
    ) -> str:
        body = {
            "snippet": {"title": title, "description": description, "categoryId": cfg.category_id},
            # Since 2026-11-02, YouTube honors public and unlisted visibility
            # for videos uploaded by an unaudited API project.
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": cfg.made_for_kids},
        }
        try:
            media = MediaFileUpload(
                str(path), mimetype="video/quicktime", chunksize=8 * 1024 * 1024, resumable=True
            )
        except OSError as exc:
            raise UploadError(f"Cannot read video {path} ({exc}).") from exc

        with media.stream():
            total = media.size()
            if progress is not None:
                progress(0, total)
            request = self._service.videos().insert(
                part="snippet,status", notifySubscribers=cfg.notify_subscribers, body=body, media_body=media
            )
            failures = 0
            response = None
            while response is None:
                try:
                    status, response = request.next_chunk()
                except RefreshError as exc:
                    raise FpvError(_REAUTHORIZE) from exc
                except (HttpError, *_NETWORK_ERRORS) as exc:
                    failures += 1
                    if isinstance(exc, HttpError) and exc.status_code not in _TRANSIENT_HTTP:
                        raise UploadError(f"YouTube upload failed ({_http_message(exc)}).") from exc
                    if failures == _UPLOAD_ATTEMPTS:
                        reason = _http_message(exc) if isinstance(exc, HttpError) else str(exc)
                        raise UploadError(
                            f"YouTube upload failed after {failures} attempt(s) ({reason})."
                        ) from exc
                    self._sleep(random.random() * 2**failures)
                    continue
                if progress is not None and status is not None and response is None:
                    progress(status.resumable_progress, total)

        if "id" not in response:
            raise UploadError("YouTube returned no video ID after the upload.")
        if progress is not None:
            progress(total, total)
        return response["id"]

    def set_thumbnail(self, video_id: str, path: Path) -> None:
        try:
            media = MediaFileUpload(str(path), mimetype="image/jpeg")
        except OSError as exc:
            raise FpvError(f"Cannot read thumbnail {path} ({exc}).") from exc

        action = "Could not set the YouTube thumbnail"
        with media.stream():
            request = self._service.thumbnails().set(videoId=video_id, media_body=media)
            try:
                self._execute_write(request, action)
            except HttpError as exc:
                reason = _http_reason(exc)
                if exc.status_code == 403 and reason == "forbidden":
                    raise FpvError(
                        "YouTube refused the custom thumbnail. Custom thumbnails may require a verified channel. "
                        "Verify your channel at https://www.youtube.com/verify."
                    ) from exc
                if exc.status_code == 429 and reason == "uploadRateLimitExceeded":
                    raise FpvError("YouTube reports too many thumbnails uploaded recently. Retry later.") from exc
                raise FpvError(f"{action} ({_http_message(exc)}).") from exc

    def add_to_playlist_top(self, playlist_id: str, video_id: str) -> str:
        body = {
            "snippet": {
                "playlistId": playlist_id,
                "position": 0,
                "resourceId": {"kind": "youtube#video", "videoId": video_id},
            }
        }
        request = self._service.playlistItems().insert(part="snippet", body=body)
        action = "Could not add the video to the playlist"
        try:
            response = self._execute_write(request, action)
        except HttpError as exc:
            if _http_reason(exc) == "manualSortRequired":
                raise FpvError("Set the playlist sort order to Manual to add the video at the top.") from exc
            raise FpvError(f"{action} ({_http_message(exc)}).") from exc

        if "id" not in response:
            raise FpvError("YouTube returned no playlist item ID after adding the video.")
        return response["id"]

    def playlist_titles(self, playlist_id: str) -> list[str]:
        items = _paged_items(
            lambda page_token: self._service.playlistItems().list(
                part="snippet", playlistId=playlist_id, maxResults=50, pageToken=page_token
            ),
            "Listing playlist items",
        )
        return [item["snippet"]["title"] for item in items]

    def list_my_playlists(self) -> list[dict[str, str | int]]:
        items = _paged_items(
            lambda page_token: self._service.playlists().list(
                part="snippet,status,contentDetails", mine=True, maxResults=50, pageToken=page_token
            ),
            "Listing playlists",
        )
        playlists: list[dict[str, str | int]] = []
        for item in items:
            playlist = {
                "id": item["id"],
                "title": item["snippet"]["title"],
                "privacyStatus": item["status"]["privacyStatus"],
            }
            details = item.get("contentDetails", {})
            if "itemCount" in details:
                playlist["itemCount"] = details["itemCount"]
            playlists.append(playlist)
        return playlists

    def channel_title(self) -> str:
        request = self._service.channels().list(part="snippet", mine=True)
        channels = _execute_read(request, "Reading the channel").get("items", [])
        if not channels:
            raise FpvError("No YouTube channel is associated with this authorization.")
        return channels[0]["snippet"]["title"]


def connect(cfg: Config, *, interactive: bool = True) -> YouTubeClient:
    creds = get_credentials(cfg) if interactive else _saved_credentials(cfg)
    if creds is None:
        raise AuthorizationNeeded("Sign in to YouTube to continue.")
    return YouTubeClient(build("youtube", "v3", credentials=creds))
