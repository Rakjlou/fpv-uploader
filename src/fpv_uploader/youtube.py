import json
import os
import random
import tempfile
import time
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from typing import Any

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
from .errors import FpvError


# Le scope youtube est requis pour playlistItems.insert, hors du périmètre de youtube.upload.
# Il couvre aussi videos.insert et playlists.list.
SCOPES = ["https://www.googleapis.com/auth/youtube"]
_REAUTHORIZE = "Autorisation YouTube expirée ou révoquée, réautorisation dans le navigateur…"
_TRANSIENT_HTTP = (500, 502, 503, 504)
_NETWORK_ERRORS = (httplib2.HttpLib2Error, OSError, HTTPException)
_UPLOAD_ATTEMPTS = 10
_PLAYLIST_ATTEMPTS = 3


class UploadError(FpvError):
    """Échec de l'envoi d'une vidéo à YouTube."""


def _load_credentials(path: Path) -> Credentials | None:
    try:
        token = json.loads(path.read_text(encoding="utf-8"))
        scopes = token.get("scopes") if isinstance(token, dict) else None
        if isinstance(scopes, str):
            scopes = scopes.split()
        # Le chargeur Google remplace les scopes stockés par ceux qu'on lui passe.
        if isinstance(scopes, list) and all(scope in scopes for scope in SCOPES):
            return Credentials.from_authorized_user_file(str(path), SCOPES)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        pass

    print(_REAUTHORIZE)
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
        raise FpvError(f"Impossible d'enregistrer l'autorisation YouTube dans {path} ({exc}).") from exc
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def get_credentials(cfg: Config) -> Credentials:
    creds = _load_credentials(cfg.token_file)
    if creds is not None:
        if creds.valid:
            return creds
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError:
                print(_REAUTHORIZE)
            except TransportError as exc:
                raise FpvError(f"Impossible de joindre le service d'autorisation YouTube ({exc}).") from exc
            else:
                _save_credentials(cfg.token_file, creds)
                return creds

    secret = cfg.client_secret_file
    readme = "Consultez la section « Configuration de l'API YouTube » du README."
    try:
        if not secret.is_file():
            raise FileNotFoundError(secret)
        flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    except FileNotFoundError as exc:
        raise FpvError(f"Fichier de configuration OAuth absent ({secret}). {readme}") from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise FpvError(f"Fichier de configuration OAuth illisible ou invalide ({secret}). {readme}") from exc
    try:
        creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    except (OAuth2Error, OSError, ValueError, Warning) as exc:
        raise FpvError(f"Échec de l'autorisation YouTube ({exc}).") from exc
    _save_credentials(cfg.token_file, creds)
    return creds


def _http_reason(error: HttpError) -> str:
    try:
        reason = json.loads(error.content)["error"]["errors"][0]["reason"]
        if isinstance(reason, str) and reason:
            return reason
    except (ValueError, KeyError, IndexError, TypeError):
        pass
    return error.reason or "raison inconnue"


def _http_message(error: HttpError) -> str:
    return f"HTTP {error.status_code} ({_http_reason(error)})"


def _execute_read(request: HttpRequest, action: str) -> dict[str, Any]:
    try:
        return request.execute()
    except HttpError as exc:
        raise FpvError(f"{action} a échoué sur YouTube ({_http_message(exc)}).") from exc
    except RefreshError as exc:
        raise FpvError(f"{_REAUTHORIZE} Relancez la commande.") from exc
    except (*_NETWORK_ERRORS, TransportError) as exc:
        raise FpvError(f"{action} a échoué sur YouTube ({exc}).") from exc


class YouTubeClient:
    def __init__(self, service: Any, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._service = service
        self._sleep = sleep

    def upload(
        self,
        path: Path,
        title: str,
        description: str,
        privacy: str,
        cfg: Config,
        progress: Callable[[str], None] = print,
    ) -> str:
        body = {
            "snippet": {"title": title, "description": description, "categoryId": cfg.category_id},
            # Depuis le 2026-11-02, YouTube respecte les statuts public et non répertorié
            # pour les vidéos envoyées par un projet API non audité.
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": cfg.made_for_kids},
        }
        try:
            media = MediaFileUpload(
                str(path), mimetype="video/quicktime", chunksize=8 * 1024 * 1024, resumable=True
            )
        except OSError as exc:
            raise UploadError(f"Impossible de lire la vidéo {path} ({exc}).") from exc

        with media.stream():
            request = self._service.videos().insert(
                part="snippet,status", notifySubscribers=cfg.notify_subscribers, body=body, media_body=media
            )
            failures = 0
            response = None
            while response is None:
                try:
                    status, response = request.next_chunk()
                except RefreshError as exc:
                    raise FpvError(f"{_REAUTHORIZE} Relancez la commande.") from exc
                except (HttpError, *_NETWORK_ERRORS) as exc:
                    failures += 1
                    if isinstance(exc, HttpError) and exc.status_code not in _TRANSIENT_HTTP:
                        raise UploadError(f"Échec de l'upload YouTube ({_http_message(exc)}).") from exc
                    if failures == _UPLOAD_ATTEMPTS:
                        reason = _http_message(exc) if isinstance(exc, HttpError) else str(exc)
                        raise UploadError(
                            f"Échec de l'upload YouTube après {failures} tentatives ({reason})."
                        ) from exc
                    self._sleep(random.random() * 2**failures)
                    continue
                if status is not None and response is None:
                    progress(f"Upload YouTube : {int(status.progress() * 100)} %")

        if "id" not in response:
            raise UploadError("YouTube n'a renvoyé aucun identifiant de vidéo après l'upload.")
        progress("Upload YouTube : 100 %")
        return response["id"]

    def add_to_playlist_top(self, playlist_id: str, video_id: str) -> str:
        body = {
            "snippet": {
                "playlistId": playlist_id,
                "position": 0,
                "resourceId": {"kind": "youtube#video", "videoId": video_id},
            }
        }
        request = self._service.playlistItems().insert(part="snippet", body=body)
        attempt = 1
        while True:
            try:
                response = request.execute()
            except HttpError as exc:
                if _http_reason(exc) == "manualSortRequired":
                    raise FpvError("Pour ajouter la vidéo en tête, passez la playlist en tri Manuel.") from exc
                if exc.status_code not in _TRANSIENT_HTTP or attempt == _PLAYLIST_ATTEMPTS:
                    raise FpvError(f"Échec de l'ajout à la playlist ({_http_message(exc)}).") from exc
                self._sleep(random.random() * 2**attempt)
                attempt += 1
            except RefreshError as exc:
                raise FpvError(f"{_REAUTHORIZE} Relancez la commande.") from exc
            except (*_NETWORK_ERRORS, TransportError) as exc:
                raise FpvError(f"Échec de l'ajout à la playlist ({exc}).") from exc
            else:
                break

        if "id" not in response:
            raise FpvError("YouTube n'a renvoyé aucun identifiant après l'ajout à la playlist.")
        return response["id"]

    def list_my_playlists(self) -> list[dict[str, str | int]]:
        playlists: list[dict[str, str | int]] = []
        page_token = None
        while True:
            request = self._service.playlists().list(
                part="snippet,status,contentDetails", mine=True, maxResults=50, pageToken=page_token
            )
            page = _execute_read(request, "La lecture des playlists")
            for item in page.get("items", []):
                playlist = {
                    "id": item["id"],
                    "title": item["snippet"]["title"],
                    "privacyStatus": item["status"]["privacyStatus"],
                }
                details = item.get("contentDetails", {})
                if "itemCount" in details:
                    playlist["itemCount"] = details["itemCount"]
                playlists.append(playlist)
            page_token = page.get("nextPageToken")
            if not page_token:
                return playlists

    def channel_title(self) -> str:
        request = self._service.channels().list(part="snippet", mine=True)
        channels = _execute_read(request, "La lecture de la chaîne").get("items", [])
        if not channels:
            raise FpvError("Aucune chaîne YouTube n'est associée à cette autorisation.")
        return channels[0]["snippet"]["title"]


def connect(cfg: Config) -> YouTubeClient:
    creds = get_credentials(cfg)
    return YouTubeClient(build("youtube", "v3", credentials=creds))
