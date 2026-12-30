"""Saves created CVs to a Google Drive folder of the app's own.

Signs in as the user with the drive.file scope, which covers only files this app created: the
rest of the Drive can't be read or changed with it. The folder can be moved anywhere in Drive;
it is found by its ID. Existing files are never overwritten.
"""

import json
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from app.config import Config
from app.search.sources import new_client

SCOPE = "https://www.googleapis.com/auth/drive.file"
DEVICE_URL = "https://oauth2.googleapis.com/device/code"
TOKEN_URL = "https://oauth2.googleapis.com/token"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_TYPE = "application/vnd.google-apps.folder"
FOLDER_NAME = "Job Tracker CVs"


class SaveError(Exception):
    pass


def login_path(config: Config) -> Path:
    return config.resolved_data_dir / "google-drive-save.json"


def write_login(path: Path, login: dict[str, str]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.unlink(missing_ok=True)
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        json.dump(login, file)
    os.replace(temporary, path)


def saver_from(config: Config) -> "DriveSaver | None":
    path = login_path(config)
    return DriveSaver(path) if path.exists() else None


class DriveSaver:
    def __init__(self, path: Path, http_client: Callable[[], httpx.Client] = new_client) -> None:
        self._path, self._http_client = path, http_client

    def save(self, name: str, files: list[tuple[str, str, bytes]]) -> str:
        """Upload (extension, MIME type, content) under one name. Returns a link to the last one."""
        try:
            login = json.loads(self._path.read_text(encoding="utf-8"))
            with self._http_client() as http:
                token = self._call(http, "Google sign-in", "POST", TOKEN_URL, data={
                    "client_id": login["client_id"], "client_secret": login["client_secret"],
                    "refresh_token": login["refresh_token"], "grant_type": "refresh_token",
                })["access_token"]
                http.headers["Authorization"] = f"Bearer {token}"
                folder = self._folder(http, login)
                name = self._free_name(http, folder, name, [extension for extension, _, _ in files])
                link = ""
                for extension, mime, content in files:
                    link = self._upload(http, folder, f"{name}.{extension}", mime, content)
                return link
        except (OSError, ValueError, KeyError) as exc:
            raise SaveError(f"Saving to Google Drive failed ({type(exc).__name__}).") from exc

    @staticmethod
    def _call(http: httpx.Client, what: str, method: str, url: str, **request: Any) -> dict[str, Any]:
        try:
            response = http.request(method, url, follow_redirects=False, **request)
        except httpx.HTTPError as exc:
            raise SaveError(f"{what} failed: no connection to Google ({type(exc).__name__})") from None
        if response.status_code == 400 and "invalid_grant" in response.text:
            raise SaveError("The Google sign-in has ended. Run: python -m app.drive_save_setup")
        if response.status_code != 200:
            raise SaveError(f"{what} failed: Google answered {response.status_code}")
        return response.json()

    def _folder(self, http: httpx.Client, login: dict[str, str]) -> str:
        if folder_id := login.get("folder_id"):
            try:
                found = self._call(http, "Opening the folder", "GET", f"{FILES_URL}/{folder_id}",
                                   params={"fields": "id,trashed"})
                if not found.get("trashed"):
                    return folder_id
            except SaveError as exc:
                if "404" not in str(exc):
                    raise
        folder_id = self._call(http, "Creating the folder", "POST", FILES_URL, params={"fields": "id"},
                               json={"name": FOLDER_NAME, "mimeType": FOLDER_TYPE})["id"]
        write_login(self._path, {**login, "folder_id": folder_id})
        return folder_id

    def _free_name(self, http: httpx.Client, folder: str, name: str, extensions: list[str]) -> str:
        """The name itself, or with (2), (3)... if it is taken."""
        taken: set[str] = set()
        page: str | None = None
        while True:
            params = {"q": f"'{folder}' in parents and trashed = false", "pageSize": 1000,
                      "fields": "nextPageToken,files(name)", **({"pageToken": page} if page else {})}
            answer = self._call(http, "Listing the folder", "GET", FILES_URL, params=params)
            taken |= {file["name"].lower() for file in answer.get("files", [])}
            page = answer.get("nextPageToken")
            if not page:
                break
        candidate, number = name, 1
        while any(f"{candidate}.{extension}".lower() in taken for extension in extensions):
            number += 1
            candidate = f"{name} ({number})"
        return candidate

    def _upload(self, http: httpx.Client, folder: str, name: str, mime: str, content: bytes) -> str:
        boundary = uuid.uuid4().hex
        details = json.dumps({"name": name, "parents": [folder]}, ensure_ascii=False)
        body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{details}\r\n"
                f"--{boundary}\r\nContent-Type: {mime}\r\n\r\n").encode() + content + f"\r\n--{boundary}--".encode()
        answer = self._call(http, "Uploading", "POST", UPLOAD_URL, content=body,
                            params={"uploadType": "multipart", "fields": "id,webViewLink"},
                            headers={"Content-Type": f"multipart/related; boundary={boundary}"})
        return str(answer.get("webViewLink", ""))
