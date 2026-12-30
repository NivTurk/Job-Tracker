"""Saving created CVs to Google Drive. Google is replaced by a small stand-in."""

import json
from pathlib import Path

import httpx
import pytest

from app.config import Config
from app.drive_save_setup import read_client, sign_in
from app.services.drive_save import FOLDER_NAME, DriveSaver, SaveError, login_path, saver_from, write_login

LOGIN = {"client_id": "id", "client_secret": "secret", "refresh_token": "refresh"}
FILES = [("docx", "application/x-docx", b"word"), ("pdf", "application/pdf", b"pdf \r\n bytes")]


class FakeGoogle:
    def __init__(self) -> None:
        self.folders: dict[str, bool] = {}  # id: trashed
        self.files: list[tuple[str, str, bytes]] = []  # folder, name, content
        self.requests: list[tuple[str, str]] = []
        self.token = httpx.Response(200, json={"access_token": "tok"})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if request.url.host == "oauth2.googleapis.com":
            return self.token
        assert request.headers["authorization"] == "Bearer tok"
        if path == "/upload/drive/v3/files":
            boundary = request.headers["content-type"].split("boundary=")[1].encode()
            _, details, content, _ = request.content.split(b"--" + boundary)
            details = json.loads(details.split(b"\r\n\r\n", 1)[1])
            self.files.append((details["parents"][0], details["name"], content.split(b"\r\n\r\n", 1)[1][:-2]))
            return httpx.Response(200, json={"id": "f", "webViewLink": f"https://drive/{len(self.files)}"})
        if request.method == "POST":
            assert json.loads(request.content)["name"] == FOLDER_NAME
            self.folders[f"folder{len(self.folders) + 1}"] = False
            return httpx.Response(200, json={"id": f"folder{len(self.folders)}"})
        if path != "/drive/v3/files":
            folder = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"trashed": self.folders[folder]}) if folder in self.folders else httpx.Response(404)
        parent = request.url.params["q"].split("'")[1]
        return httpx.Response(200, json={"files": [{"name": n} for f, n, _ in self.files if f == parent]})


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


@pytest.fixture
def path(tmp_path: Path) -> Path:
    write_login(tmp_path / "login.json", LOGIN)
    return tmp_path / "login.json"


@pytest.fixture
def saver(path: Path, google: FakeGoogle) -> DriveSaver:
    return DriveSaver(path, lambda: httpx.Client(transport=httpx.MockTransport(google)))


def test_uploads_to_its_own_folder_and_returns_the_pdf(saver, google, path) -> None:  # type: ignore[no-untyped-def]
    assert saver.save("Niv Turk CV Acme מפתח", FILES) == "https://drive/2"
    assert google.files == [("folder1", "Niv Turk CV Acme מפתח.docx", b"word"),
                            ("folder1", "Niv Turk CV Acme מפתח.pdf", b"pdf \r\n bytes")]
    assert json.loads(path.read_text())["folder_id"] == "folder1"


def test_existing_files_are_never_replaced(saver, google) -> None:  # type: ignore[no-untyped-def]
    for _ in range(3):
        saver.save("CV", FILES)
    assert [name for _, name, _ in google.files] == [
        "CV.docx", "CV.pdf", "CV (2).docx", "CV (2).pdf", "CV (3).docx", "CV (3).pdf"]
    assert len(google.folders) == 1
    assert {method for method, _ in google.requests} == {"GET", "POST"}  # nothing is changed or deleted


@pytest.mark.parametrize("gone", ["trashed", "deleted"])
def test_a_missing_folder_is_made_again(saver, google, gone: str) -> None:  # type: ignore[no-untyped-def]
    saver.save("CV", FILES)
    if gone == "trashed":
        google.folders["folder1"] = True
    else:
        google.folders["other"] = google.folders.pop("folder1")
    saver.save("CV", FILES)
    assert google.files[-1][:2] == ("folder2", "CV.pdf")


def test_ended_sign_in_and_other_errors(saver, google, path) -> None:  # type: ignore[no-untyped-def]
    google.token = httpx.Response(400, json={"error": "invalid_grant"})
    with pytest.raises(SaveError, match="has ended"):
        saver.save("CV", FILES)
    google.token = httpx.Response(500)
    with pytest.raises(SaveError, match="500"):
        saver.save("CV", FILES)
    path.write_text("{}")
    with pytest.raises(SaveError):
        saver.save("CV", FILES)


def test_saver_only_after_signing_in(tmp_path: Path) -> None:
    config = Config(_env_file=None, data_dir=tmp_path)
    assert saver_from(config) is None
    write_login(login_path(config), LOGIN)
    assert saver_from(config) is not None


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"installed": {"client_id": "x"}}'])
def test_wrong_client_file(text: str) -> None:
    with pytest.raises(SaveError):
        read_client(text)


def test_sign_in_waits_for_the_approval(capsys: pytest.CaptureFixture[str]) -> None:
    assert read_client('{"installed": {"client_id": "a", "client_secret": "b"}}') == ("a", "b")
    polls = [(428, {"error": "authorization_pending"}), (403, {"error": "slow_down"}), (200, {"refresh_token": "r"})]
    waits: list[int] = []

    def google(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device/code":
            assert b"drive.file" in request.content
            return httpx.Response(200, json={"device_code": "d", "user_code": "ABCD-EFGH", "expires_in": 1800,
                                             "interval": 5, "verification_url": "https://www.google.com/device"})
        status, body = polls.pop(0)
        return httpx.Response(status, json=body)

    with httpx.Client(transport=httpx.MockTransport(google)) as http:
        assert sign_in(http, "a", "b", waits.append) == "r"
    assert waits == [5, 5, 10] and "ABCD-EFGH" in capsys.readouterr().out


def test_sign_in_refused() -> None:
    def google(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device/code":
            return httpx.Response(200, json={"device_code": "d", "user_code": "X", "expires_in": 60, "verification_url": "u"})
        return httpx.Response(403, json={"error": "access_denied"})

    with httpx.Client(transport=httpx.MockTransport(google)) as http, pytest.raises(SaveError, match="access_denied"):
        sign_in(http, "a", "b", lambda _s: None)
