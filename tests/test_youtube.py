import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httplib2
import pytest
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaUploadProgress
from PIL import Image

from fpv_uploader import youtube
from fpv_uploader.cli import main
from fpv_uploader.config import Config
from fpv_uploader.errors import FpvError
from fpv_uploader.youtube import SCOPES, UploadError, YouTubeClient, authorization, get_credentials


class FakeRequest:
    def __init__(self, *outcomes: object) -> None:
        self._outcomes = iter(outcomes)
        self.calls = 0

    def _result(self) -> Any:
        self.calls += 1
        result = next(self._outcomes)
        if isinstance(result, Exception):
            raise result
        return result

    def next_chunk(self) -> tuple[MediaUploadProgress | None, dict[str, str] | None]:
        return self._result()

    def execute(self) -> dict[str, Any]:
        return self._result()


class FakeResource:
    def __init__(self, *requests: FakeRequest) -> None:
        self._requests = iter(requests)
        self.calls: list[dict[str, Any]] = []

    def insert(self, **kwargs: Any) -> FakeRequest:
        self.calls.append(kwargs)
        return next(self._requests)

    def list(self, **kwargs: Any) -> FakeRequest:
        self.calls.append(kwargs)
        return next(self._requests)

    def set(self, **kwargs: Any) -> FakeRequest:
        return self.insert(**kwargs)


class FakeService:
    def __init__(self, **resources: FakeResource) -> None:
        self._resources = resources

    def videos(self) -> FakeResource:
        return self._resources["videos"]

    def playlistItems(self) -> FakeResource:
        return self._resources["playlist_items"]

    def thumbnails(self) -> FakeResource:
        return self._resources["thumbnails"]

    def playlists(self) -> FakeResource:
        return self._resources["playlists"]

    def channels(self) -> FakeResource:
        return self._resources["channels"]


def http_error(status: int, reason: str) -> HttpError:
    content = {"error": {"message": "Test error", "errors": [{"reason": reason}]}}
    return HttpError(httplib2.Response({"status": str(status)}), json.dumps(content).encode("utf-8"))


@pytest.fixture
def video(tmp_path: Path) -> Path:
    path = tmp_path / "video ©.mov"
    path.write_bytes(b"media")
    return path


@pytest.fixture
def credentials_config(tmp_path: Path) -> Config:
    cfg = Config(token_file=tmp_path / "token.json", client_secret_file=tmp_path / "client_secret.json")
    cfg.client_secret_file.write_text("{}", encoding="utf-8")
    return cfg


@pytest.fixture
def mock_flow(monkeypatch: pytest.MonkeyPatch) -> Mock:
    flow_factory = Mock()
    new_creds = Mock(spec=Credentials)
    new_creds.to_json.return_value = json.dumps({"token": "new-token", "scopes": SCOPES})
    flow_factory.return_value.run_local_server.return_value = new_creds
    monkeypatch.setattr(youtube.InstalledAppFlow, "from_client_secrets_file", flow_factory)
    return flow_factory


@pytest.mark.parametrize(("privacy", "notify", "kids"), [
    ("public", True, False), ("unlisted", False, True), ("private", False, False),
])
def test_upload_sends_metadata_and_resumable_media(video: Path, privacy: str, notify: bool, kids: bool) -> None:
    size = video.stat().st_size
    request = FakeRequest((MediaUploadProgress(2, size), None), (None, {"id": "video123"}))
    videos = FakeResource(request)
    client = YouTubeClient(FakeService(videos=videos))
    cfg = Config(category_id="17", notify_subscribers=notify, made_for_kids=kids)
    progress: list[tuple[int, int]] = []

    assert client.upload(video, "Flight #25", "Music", privacy, cfg,
                         lambda done, total: progress.append((done, total))) == "video123"
    assert request.calls == 2
    assert progress == [(0, size), (2, size), (size, size)]
    (upload,) = videos.calls
    media = upload.pop("media_body")
    assert upload == {
        "part": "snippet,status",
        "notifySubscribers": notify,
        "body": {
            "snippet": {"title": "Flight #25", "description": "Music", "categoryId": "17"},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": kids},
        },
    }
    assert isinstance(media, MediaFileUpload)
    assert media.mimetype() == "video/quicktime"
    assert media.chunksize() == 8 * 1024 * 1024
    assert media.resumable()
    assert media.stream().name == str(video)
    assert media.stream().closed


def test_upload_callback_stops_chunks_and_closes_media(video: Path) -> None:
    request = FakeRequest((MediaUploadProgress(1, video.stat().st_size), None), (None, {"id": "video123"}))
    videos = FakeResource(request)
    sleep = Mock()
    client = YouTubeClient(FakeService(videos=videos), sleep=sleep)
    cancelled = OSError("Cancelled by callback")

    def progress(done, total):
        if done:
            raise cancelled

    with pytest.raises(OSError) as exc:
        client.upload(video, "Flight", "", "private", Config(), progress)
    assert exc.value is cancelled
    assert request.calls == 1
    assert videos.calls[0]["media_body"].stream().closed
    sleep.assert_not_called()


@pytest.mark.parametrize(
    "transient_error", [http_error(503, "backendError"), httplib2.HttpLib2Error(), OSError(), HTTPException()]
)
def test_upload_retries_same_request(
    video: Path, monkeypatch: pytest.MonkeyPatch, transient_error: Exception
) -> None:
    monkeypatch.setattr(youtube.random, "random", lambda: 0.25)
    request = FakeRequest(transient_error, (None, {"id": "video123"}))
    videos = FakeResource(request)
    sleeps: list[float] = []
    client = YouTubeClient(FakeService(videos=videos), sleep=sleeps.append)

    assert client.upload(video, "Flight", "Music", "public", Config()) == "video123"
    assert request.calls == 2
    assert len(videos.calls) == 1
    assert sleeps == [0.5]


def test_upload_stops_after_ten_failed_attempts(video: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(youtube.random, "random", lambda: 0.25)
    request = FakeRequest(*(http_error(503, "backendError") for _ in range(10)))
    sleeps: list[float] = []
    client = YouTubeClient(FakeService(videos=FakeResource(request)), sleep=sleeps.append)

    with pytest.raises(UploadError, match=r"10 attempt\(s\).*HTTP 503.*backendError"):
        client.upload(video, "Flight", "Music", "public", Config())

    assert request.calls == 10
    assert sleeps == [0.25 * 2**attempt for attempt in range(1, 10)]


@pytest.mark.parametrize(
    ("outcome", "error_type", "message"),
    [
        (http_error(400, "invalidTitle"), UploadError, r"HTTP 400.*invalidTitle"),
        ((None, {}), UploadError, "no video ID"),
        (
            RefreshError("invalid_grant"), FpvError,
            r"^YouTube authorization expired or was revoked\. Run the command again to reauthorize in the browser\.$",
        ),
    ],
)
def test_upload_fails_without_retry(
    video: Path, outcome: object, error_type: type[FpvError], message: str
) -> None:
    request = FakeRequest(outcome)
    sleep = Mock()
    client = YouTubeClient(FakeService(videos=FakeResource(request)), sleep=sleep)

    with pytest.raises(error_type, match=message):
        client.upload(video, "Flight", "Music", "public", Config())

    assert request.calls == 1
    sleep.assert_not_called()


def test_add_to_playlist_retries_transient_error_and_uses_position_zero() -> None:
    request = FakeRequest(http_error(502, "backendError"), {"id": "item123"})
    items = FakeResource(request)
    sleep = Mock()
    client = YouTubeClient(FakeService(playlist_items=items), sleep=sleep)

    assert client.add_to_playlist_top("PL-id", "video123") == "item123"
    assert request.calls == 2
    sleep.assert_called_once()
    assert items.calls == [
        {
            "part": "snippet",
            "body": {
                "snippet": {
                    "playlistId": "PL-id",
                    "position": 0,
                    "resourceId": {"kind": "youtube#video", "videoId": "video123"},
                }
            },
        }
    ]


@pytest.mark.parametrize(
    ("status", "reason", "message", "attempts"),
    [
        (400, "manualSortRequired", "Set the playlist sort order to Manual", 1),
        (403, "playlistForbidden", r"HTTP 403.*playlistForbidden", 1),
        (504, "backendError", r"HTTP 504.*backendError", 3),
    ],
)
def test_add_to_playlist_reports_http_errors(status: int, reason: str, message: str, attempts: int) -> None:
    request = FakeRequest(*(http_error(status, reason) for _ in range(attempts)))
    sleep = Mock()
    client = YouTubeClient(FakeService(playlist_items=FakeResource(request)), sleep=sleep)

    with pytest.raises(FpvError, match=message):
        client.add_to_playlist_top("PL-id", "video123")

    assert request.calls == attempts
    assert sleep.call_count == attempts - 1


def test_set_thumbnail_sends_jpeg_and_retries_transient_error(tmp_path: Path) -> None:
    path = tmp_path / "flight.jpg"
    Image.new("RGB", (16, 9)).save(path)
    request = FakeRequest(http_error(503, "backendError"), {})
    thumbnails = FakeResource(request)
    sleep = Mock()
    client = YouTubeClient(FakeService(thumbnails=thumbnails), sleep=sleep)

    client.set_thumbnail("video123", path)

    (call,) = thumbnails.calls
    assert call["videoId"] == "video123"
    media = call["media_body"]
    assert isinstance(media, MediaFileUpload)
    assert media.mimetype() == "image/jpeg"
    assert media.stream().name == str(path)
    assert media.stream().closed
    assert request.calls == 2
    sleep.assert_called_once()


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (http_error(403, "forbidden"), r"refused the custom thumbnail.*www\.youtube\.com/verify"),
        (http_error(429, "uploadRateLimitExceeded"), "too many thumbnails uploaded recently"),
        (RefreshError("invalid_grant"), "Run the command again to reauthorize"),
    ],
)
def test_set_thumbnail_reports_errors(tmp_path: Path, error: Exception, message: str) -> None:
    path = tmp_path / "flight.jpg"
    Image.new("RGB", (16, 9)).save(path)
    request = FakeRequest(error)
    sleep = Mock()
    client = YouTubeClient(FakeService(thumbnails=FakeResource(request)), sleep=sleep)

    with pytest.raises(FpvError, match=message):
        client.set_thumbnail("video123", path)

    assert request.calls == 1
    sleep.assert_not_called()


def playlist_item(playlist_id: str, title: str, privacy: str, *, count: int | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": playlist_id,
        "snippet": {"title": title},
        "status": {"privacyStatus": privacy},
    }
    if count is not None:
        item["contentDetails"] = {"itemCount": count}
    return item


def test_playlist_titles_paginates() -> None:
    items = FakeResource(
        FakeRequest({"items": [{"snippet": {"title": "Flight #25"}}], "nextPageToken": "next"}),
        FakeRequest({"items": [{"snippet": {"title": "Private video"}}, {"snippet": {"title": "Flight #30"}}]}),
    )
    client = YouTubeClient(FakeService(playlist_items=items))

    assert client.playlist_titles("PL-id") == ["Flight #25", "Private video", "Flight #30"]
    assert items.calls == [
        {"part": "snippet", "playlistId": "PL-id", "maxResults": 50, "pageToken": token}
        for token in (None, "next")
    ]


def test_list_my_playlists_paginates_and_preserves_optional_count() -> None:
    playlists = FakeResource(
        FakeRequest({"items": [playlist_item("PL-1", "Night Flights", "public", count=0)], "nextPageToken": "next"}),
        FakeRequest({"items": [playlist_item("PL-2", "Daytime Flights", "unlisted")]}),
    )
    client = YouTubeClient(FakeService(playlists=playlists))

    assert client.list_my_playlists() == [
        {"id": "PL-1", "title": "Night Flights", "privacyStatus": "public", "itemCount": 0},
        {"id": "PL-2", "title": "Daytime Flights", "privacyStatus": "unlisted"},
    ]
    assert playlists.calls == [
        {"part": "snippet,status,contentDetails", "mine": True, "maxResults": 50, "pageToken": token}
        for token in (None, "next")
    ]


def mock_saved_credentials(cfg: Config, monkeypatch: pytest.MonkeyPatch, *, expired: bool) -> tuple[Mock, Mock]:
    cfg.token_file.write_text(json.dumps({"token": "old-token", "scopes": SCOPES}), encoding="utf-8")
    creds = Mock(spec=Credentials, valid=not expired, expired=expired, refresh_token="refresh-token")
    loader = Mock(return_value=creds)
    monkeypatch.setattr(youtube.Credentials, "from_authorized_user_file", loader)
    return creds, loader


@pytest.mark.parametrize(("token", "has_secret", "result"), [
    ("ready", False, "ready"),
    ("refresh", False, "ready"),
    ("revoked", True, "authorization needed"),
    ("invalid", True, "authorization needed"),
    ("absent", True, "authorization needed"),
    ("absent", False, "client secret missing"),
])
def test_authorization_checks_without_opening_a_browser(
    credentials_config, monkeypatch, mock_flow, capsys, token, has_secret, result,
) -> None:
    cfg = credentials_config
    if not has_secret:
        cfg.client_secret_file.unlink()
    if token == "invalid":
        cfg.token_file.write_text("{", encoding="utf-8")
    if token in {"ready", "refresh", "revoked"}:
        creds, _ = mock_saved_credentials(cfg, monkeypatch, expired=token != "ready")
        creds.to_json.return_value = '{"token": "refreshed"}'
        if token == "revoked":
            creds.refresh.side_effect = RefreshError("invalid_grant")
    assert authorization(cfg) == result
    if token == "refresh":
        creds.refresh.assert_called_once()
        assert cfg.token_file.read_text(encoding="utf-8") == creds.to_json.return_value
    mock_flow.assert_not_called()
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("error", [
    TransportError("offline"), OSError("CA bundle missing"), RefreshError("backend unavailable", retryable=True),
])
def test_authorization_reports_network_failure(credentials_config, monkeypatch, mock_flow, error) -> None:
    creds, _ = mock_saved_credentials(credentials_config, monkeypatch, expired=True)
    creds.refresh.side_effect = error
    with pytest.raises(FpvError, match="Cannot reach the YouTube authorization service"):
        authorization(credentials_config)
    mock_flow.assert_not_called()


def test_auth_reuses_valid_token(
    credentials_config: Config, monkeypatch: pytest.MonkeyPatch, mock_flow: Mock
) -> None:
    cfg = credentials_config
    creds, loader = mock_saved_credentials(cfg, monkeypatch, expired=False)
    cfg.client_secret_file.unlink()

    assert get_credentials(cfg) is creds

    loader.assert_called_once_with(str(cfg.token_file), SCOPES)
    creds.refresh.assert_not_called()
    mock_flow.assert_not_called()
    assert json.loads(cfg.token_file.read_text(encoding="utf-8"))["token"] == "old-token"


def test_auth_refresh_persists_token_without_flow(
    credentials_config: Config, monkeypatch: pytest.MonkeyPatch, mock_flow: Mock
) -> None:
    cfg = credentials_config
    creds, _ = mock_saved_credentials(cfg, monkeypatch, expired=True)
    creds.to_json.return_value = json.dumps({"token": "refreshed-token", "scopes": SCOPES})
    request = Mock()
    monkeypatch.setattr(youtube, "Request", request)
    cfg.client_secret_file.unlink()

    assert get_credentials(cfg) is creds

    request.assert_called_once_with()
    creds.refresh.assert_called_once_with(request.return_value)
    mock_flow.assert_not_called()
    assert cfg.token_file.read_text(encoding="utf-8") == creds.to_json.return_value


def assert_oauth_flow(cfg: Config, flow_factory: Mock) -> None:
    flow_factory.assert_called_once_with(str(cfg.client_secret_file), SCOPES)
    flow_factory.return_value.run_local_server.assert_called_once_with(
        port=0, access_type="offline", prompt="consent"
    )


def test_auth_refresh_error_runs_flow_and_atomically_replaces_token(
    credentials_config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mock_flow: Mock
) -> None:
    cfg = credentials_config
    creds, _ = mock_saved_credentials(cfg, monkeypatch, expired=True)
    creds.refresh.side_effect = RefreshError("invalid_grant")
    request = Mock()
    monkeypatch.setattr(youtube, "Request", request)
    replace = Mock(wraps=youtube.os.replace)
    monkeypatch.setattr(youtube.os, "replace", replace)
    new_creds = mock_flow.return_value.run_local_server.return_value

    assert get_credentials(cfg) is new_creds

    creds.refresh.assert_called_once_with(request.return_value)
    assert_oauth_flow(cfg, mock_flow)
    assert capsys.readouterr().out == (
        "YouTube authorization expired or was revoked. Reopening the browser to reauthorize.\n"
    )
    replace.assert_called_once()
    source, target = replace.call_args.args
    assert source != target == cfg.token_file
    assert source.parent == target.parent
    assert not source.exists()
    assert target.read_text(encoding="utf-8") == new_creds.to_json.return_value


@pytest.mark.parametrize(
    "token_content",
    [None, b"{", b"\xff", b"{}", b'{"scopes": ["https://www.googleapis.com/auth/youtube.upload"]}'],
)
def test_auth_runs_flow_for_absent_or_unusable_token(
    credentials_config: Config, capsys: pytest.CaptureFixture[str], mock_flow: Mock, token_content: bytes | None
) -> None:
    cfg = credentials_config
    if token_content is not None:
        cfg.token_file.write_bytes(token_content)
    new_creds = mock_flow.return_value.run_local_server.return_value

    assert get_credentials(cfg) is new_creds

    assert_oauth_flow(cfg, mock_flow)
    output = capsys.readouterr().out
    assert ("Reopening the browser to reauthorize." in output) is (token_content is not None)
    assert cfg.token_file.read_text(encoding="utf-8") == new_creds.to_json.return_value


def test_auth_loads_token_written_by_google(credentials_config: Config, mock_flow: Mock) -> None:
    cfg = credentials_config
    creds = Credentials(
        token="token", refresh_token="refresh", client_id="id", client_secret="secret", scopes=SCOPES,
        expiry=(datetime.now(UTC) + timedelta(hours=1)).replace(tzinfo=None),
    )
    cfg.token_file.write_text(creds.to_json(), encoding="utf-8")

    loaded = get_credentials(cfg)

    assert loaded.valid
    assert loaded.token == "token"
    mock_flow.assert_not_called()


def test_auth_missing_client_secret_points_to_readme(credentials_config: Config, mock_flow: Mock) -> None:
    cfg = credentials_config
    cfg.client_secret_file.unlink()

    with pytest.raises(FpvError, match=r"client_secret\.json.*YouTube API setup.*README"):
        get_credentials(cfg)

    mock_flow.assert_not_called()
    assert not cfg.token_file.exists()


@pytest.fixture
def cli_youtube(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[FakeService], list[str]]:
    config_path = tmp_path / "custom.yaml"
    config_path.write_text("token_file: custom-token.json\n", encoding="utf-8")

    def configure(service: FakeService) -> list[str]:
        creds = Mock(spec=Credentials)

        def get_mock_credentials(cfg: Config) -> Credentials:
            assert cfg.token_file == tmp_path / "custom-token.json"
            return creds

        def build_mock_service(api: str, version: str, *, credentials: Credentials) -> FakeService:
            assert (api, version, credentials) == ("youtube", "v3", creds)
            return service

        monkeypatch.setattr(youtube, "get_credentials", get_mock_credentials)
        monkeypatch.setattr(youtube, "build", build_mock_service)
        return ["--config", str(config_path)]

    return configure


def test_cli_auth_displays_channel_title(
    cli_youtube: Callable[[FakeService], list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    channels = FakeResource(FakeRequest({"items": [{"snippet": {"title": "My FPV Channel"}}]}))

    assert main(["auth", *cli_youtube(FakeService(channels=channels))]) == 0
    assert channels.calls == [{"part": "snippet", "mine": True}]
    assert capsys.readouterr().out == "Connected to channel: My FPV Channel\n"


def test_cli_playlists_displays_table(
    cli_youtube: Callable[[FakeService], list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    playlists = FakeResource(FakeRequest({"items": [
        playlist_item("PL-1", "Night Flights", "public", count=2),
        playlist_item("PL-2", "Daytime Flights", "unlisted"),
    ]}))

    assert main(["playlists", *cli_youtube(FakeService(playlists=playlists))]) == 0
    rows = [re.split(r" {2,}", line) for line in capsys.readouterr().out.splitlines()]
    assert rows == [
        ["ID", "Title", "Visibility", "Video count"],
        ["PL-1", "Night Flights", "public", "2"],
        ["PL-2", "Daytime Flights", "unlisted", "—"],
    ]
