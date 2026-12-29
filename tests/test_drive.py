import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from helpers import SAMPLE_CV_LINES, make_docx
from sqlalchemy import select

from app.config import Config
from app.models import CvFile, DriveFile
from app.services import drive_sync
from app.services.cv_store import base_cvs, store_cv, set_base_cv
from app.services.drive import FOLDER_TYPE, DriveError, parse_key
from app.services.drive_sync import choose_base, forget_base, is_connected, key_path, sync_drive
from app.services.job_scan import JobScanner

TOP, SUB = "top-folder-id", "base-folder-id"


@pytest.fixture(scope="module")
def key_text() -> str:
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return json.dumps({"type": "service_account", "client_email": "cv@x.iam", "private_key_id": "1",
                       "private_key": pem.decode()})


class FakeDrive:
    def __init__(self) -> None:
        self.files: dict[str, tuple[str, str, str, bytes]] = {}  # id: folder, name, modified, content
        self.downloads: list[str] = []
        self.methods: set[tuple[str, str]] = set()
        self.shared = True

    def put(self, file_id: str, name: str, text: str, folder: str = TOP, modified: str = "2026-01-01") -> None:
        self.files[file_id] = (folder, name, modified, make_docx([*SAMPLE_CV_LINES, text]))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.methods.add((request.method, request.url.host))
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "tok"})
        assert request.headers["authorization"] == "Bearer tok"
        file_id = request.url.path.rsplit("/", 1)[1]
        if file_id == TOP:
            return httpx.Response(200 if self.shared else 404, json={"id": TOP})
        if request.url.params.get("alt") == "media":
            self.downloads.append(file_id)
            return httpx.Response(200, content=self.files[file_id][3])
        parent = request.url.params["q"].split("'")[1]
        files = [{"id": i, "name": n, "mimeType": "x", "modifiedTime": m, "md5Checksum": str(hash(c)), "size": str(len(c))}
                 for i, (f, n, m, c) in self.files.items() if f == parent]
        if parent == TOP:
            files.append({"id": SUB, "name": "Base", "mimeType": FOLDER_TYPE})
        return httpx.Response(200, json={"files": files})


@pytest.fixture
def drive() -> FakeDrive:
    return FakeDrive()


@pytest.fixture
def sync(session, tmp_path: Path, key_text: str, drive: FakeDrive):  # type: ignore[no-untyped-def]
    config = Config(_env_file=None, data_dir=tmp_path, drive_cv_folder_id=TOP, drive_cv_name="Niv Turk")
    assert not is_connected(config)
    key_path(config).write_text(key_text, encoding="utf-8")
    return lambda: sync_drive(session, config, lambda: httpx.Client(transport=httpx.MockTransport(drive)))


def test_only_matching_files_are_downloaded_and_only_once(session, sync, drive) -> None:
    drive.put("mine-file-1", "Niv_Turk_CV_NOC.docx", "a")
    drive.put("mine-file-2", "Niv Turk CV Base - Low-Level.docx", "b", SUB)
    drive.put("other-person", "CV - Someone Else.docx", "c")
    drive.put("grades-file", "Grade Sheet.pdf", "d")
    drive.put("word-temp-1", "~$Niv Turk CV.docx", "e")
    result = sync()
    assert (result.matching, result.skipped, result.updated) == (2, 3, 2)
    assert sorted(drive.downloads) == ["mine-file-1", "mine-file-2"]
    assert sync().updated == 0 and len(drive.downloads) == 2
    assert drive.methods == {("POST", "oauth2.googleapis.com"), ("GET", "www.googleapis.com")}


def test_base_cvs_are_found_and_follow_edits(session, sync, drive) -> None:
    drive.put("embedded-id", "Niv Turk CV Base - Embedded.docx", "v1", SUB)
    drive.put("network-file", "Niv Turk CV Networking.docx", "x", SUB)
    drive.put("based-file-1", "Niv Turk CV System based.docx", "newer", modified="2026-05-01")
    sync()
    assert {role: cv.original_name for role, cv in base_cvs(session).items()} == {
        "systems": "Niv Turk CV Base - Embedded.docx", "netsec": "Niv Turk CV Networking.docx"}

    drive.put("embedded-id", "Niv Turk CV Base - Embedded.docx", "version two", SUB, "2026-06-01")
    sync()
    assert "version two" in base_cvs(session)["systems"].text
    # Older versions stay, each with its own date.
    assert sorted(cv.modified for cv in session.scalars(select(CvFile))) == ["2026-01-01", "2026-01-01", "2026-05-01", "2026-06-01"]

    choose_base(session, "systems", session.get(DriveFile, "based-file-1"))
    sync()
    assert "newer" in base_cvs(session)["systems"].text


def test_a_base_cv_set_by_hand_stays(session, sync, drive, tmp_path) -> None:
    mine, _ = store_cv(session, tmp_path, "mine.docx", make_docx([*SAMPLE_CV_LINES, "by hand"]), 10**7)
    set_base_cv(session, "systems", mine)
    forget_base(session, "systems")
    drive.put("embedded-id", "Niv Turk CV Base - Embedded.docx", "v1", SUB)
    sync()
    assert base_cvs(session)["systems"] is mine


def test_removed_and_broken_files(session, sync, drive) -> None:
    drive.put("mine-file-1", "Niv Turk CV.docx", "a")
    sync()
    folder, name, modified, _ = drive.files["mine-file-1"]
    drive.files["mine-file-1"] = (folder, name, modified, b"not a document")
    assert len(sync().problems) == 1 and len(sync().problems) == 1
    assert len(drive.downloads) == 2  # not downloaded again while unchanged
    assert session.get(DriveFile, "mine-file-1").cv_file_id is not None
    drive.files.clear()
    sync()
    assert session.scalars(select(DriveFile)).all() == []
    assert len(session.scalars(select(CvFile)).all()) == 1


def test_folder_not_shared_says_with_whom_and_keeps_everything(session, sync, drive) -> None:
    drive.put("mine-file-1", "Niv Turk CV.docx", "a")
    sync()
    drive.shared = False
    with pytest.raises(DriveError, match="cv@x.iam"):
        sync()
    assert session.get(DriveFile, "mine-file-1") is not None


def test_scan_goes_on_when_drive_fails(session, monkeypatch) -> None:
    from app.models import ScanRun
    from app.services import job_scan

    def fail(_session) -> None:  # type: ignore[no-untyped-def]
        raise DriveError("no connection")

    monkeypatch.setattr(job_scan, "SOURCES", {})
    JobScanner(lambda: session, None, None, "http://app", refresh_cvs=fail).run("manual")
    run = session.scalars(select(ScanRun)).one()
    assert "Google Drive: no connection" in run.problems and run.finished_at


@pytest.mark.parametrize("text", ["", "[]", '{"type": "authorized_user"}', "{}"])
def test_wrong_key_file(text: str) -> None:
    with pytest.raises(DriveError):
        parse_key(text)


def test_settings_page(client, monkeypatch) -> None:
    page = client.get("/settings").text
    assert "Google Drive" not in page
    assert client.post("/settings/drive/sync").status_code == 502
    assert client.post("/settings/drive/base", data={"role": "systems", "drive_file": "nope"}).status_code == 422
    from app.web.routes import settings as routes

    monkeypatch.setattr(routes, "is_connected", lambda _config: True)
    monkeypatch.setattr(routes, "sync_drive", lambda *_a: drive_sync.SyncResult(matching=4, updated=2))
    assert "4 CVs, 2 new or changed" in client.post("/settings/drive/sync").text
