"""Read-only access to one Google Drive folder, signed in as a service account.

A service account is a technical Google account with no files of its own. The CV folder is
shared with it as viewer, so Google itself keeps it out of the rest of the Drive and stops it
from changing anything. Ending the share ends the access.

Errors carry a status and a short reason, never a key, a token or file content.
"""

import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

SCOPE = "https://www.googleapis.com/auth/drive.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
FOLDER_TYPE = "application/vnd.google-apps.folder"
MAX_FOLDERS = 50
_ID = re.compile(r"[A-Za-z0-9_-]{10,200}")


class DriveError(Exception):
    pass


@dataclass(frozen=True)
class DriveItem:
    id: str
    name: str
    folder: str  # name of the subfolder it is in, "" at the top
    modified: str  # RFC 3339, UTC, so it sorts as text
    md5: str
    size: int


def parse_key(text: str) -> dict[str, str]:
    try:
        key = json.loads(text)
        fields = {name: key[name] for name in ("type", "client_email", "private_key_id", "private_key")}
    except (ValueError, KeyError, TypeError):
        raise DriveError("This is not a Google service account key (a JSON file).") from None
    if fields["type"] != "service_account" or not all(isinstance(value, str) for value in fields.values()):
        raise DriveError("This is not a Google service account key (a JSON file).")
    return fields


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _signed_claim(key: dict[str, str], now: int) -> str:
    """The signed statement (JWT, RS256) that Google exchanges for a one-hour token."""
    header = {"alg": "RS256", "typ": "JWT", "kid": key["private_key_id"]}
    claim = {"iss": key["client_email"], "scope": SCOPE, "aud": TOKEN_URL, "iat": now, "exp": now + 3600}
    body = ".".join(_b64(json.dumps(part).encode()) for part in (header, claim))
    try:
        private_key = serialization.load_pem_private_key(key["private_key"].encode(), password=None)
        signature = private_key.sign(body.encode(), padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr, call-arg]
    except (ValueError, TypeError):
        raise DriveError("The Google key is damaged.") from None
    return f"{body}.{_b64(signature)}"


class DriveFolder:
    def __init__(self, key: dict[str, str], folder_id: str, http: httpx.Client) -> None:
        if not _ID.fullmatch(folder_id):
            raise DriveError("The Drive folder ID is not valid.")
        self._key, self._folder_id, self._http = key, folder_id, http
        self._token = ""

    def _send(self, what: str, method: str, url: str, **request: Any) -> httpx.Response:
        try:
            # No redirects: they would carry the token to another address.
            response = self._http.request(method, url, follow_redirects=False, **request)
        except httpx.HTTPError as exc:
            raise DriveError(f"{what} failed: no connection to Google ({type(exc).__name__})") from None
        if response.status_code == 404:
            raise DriveError(f"{what} failed: not found. Is the folder shared with {self._key['client_email']}?")
        if response.status_code != 200:
            raise DriveError(f"{what} failed: Google answered {response.status_code} ({_reason(response)})")
        return response

    def _get(self, what: str, url: str, params: dict[str, Any]) -> httpx.Response:
        if not self._token:
            answer = self._send("Google sign-in", "POST", TOKEN_URL, data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": _signed_claim(self._key, int(time.time())),
            })
            self._token = answer.json()["access_token"]
        return self._send(what, "GET", url, params=params, headers={"Authorization": f"Bearer {self._token}"})

    def list(self) -> list[DriveItem]:
        """Every file in the folder and its subfolders, without the trash."""
        # Listing a folder the account can't see gives an empty list, so open it first.
        self._get("Opening the CV folder", f"{FILES_URL}/{self._folder_id}", {"fields": "id"})
        items: list[DriveItem] = []
        folders, seen = [(self._folder_id, "")], {self._folder_id}
        while folders:
            folder_id, folder_name = folders.pop()
            page = None
            while True:
                params = {
                    "q": f"'{folder_id}' in parents and trashed = false", "pageSize": 1000,
                    "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,md5Checksum,size)",
                }
                if page:
                    params["pageToken"] = page
                answer = self._get("Listing the CV folder", FILES_URL, params).json()
                for file in answer.get("files", []):
                    if not _ID.fullmatch(file["id"]):
                        continue
                    if file["mimeType"] == FOLDER_TYPE:
                        if file["id"] not in seen and len(seen) < MAX_FOLDERS:
                            seen.add(file["id"])
                            folders.append((file["id"], file["name"]))
                    elif file.get("md5Checksum"):  # Google Docs have none and can't be downloaded as they are
                        items.append(DriveItem(file["id"], file["name"], folder_name, file.get("modifiedTime", ""),
                                               file["md5Checksum"], int(file.get("size", 0))))
                page = answer.get("nextPageToken")
                if not page:
                    break
        return items

    def content(self, item: DriveItem) -> bytes:
        return self._get("Reading a CV", f"{FILES_URL}/{item.id}", {"alt": "media"}).content


def _reason(response: httpx.Response) -> str:
    """Google's short error code only."""
    try:
        error = response.json()["error"]
        code = error if isinstance(error, str) else error["errors"][0]["reason"]
    except (ValueError, KeyError, TypeError, IndexError):
        return "unknown"
    return code if isinstance(code, str) and re.fullmatch(r"\w{1,60}", code) else "unknown"
