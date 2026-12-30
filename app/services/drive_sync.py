"""Keeps a copy of the CVs from the Drive folder and keeps the base CVs on their latest version.

Only PDF and DOCX files whose name contains the configured text are downloaded: the folder
can hold other people's CVs and other documents. Nothing is deleted here when a file leaves
the folder, because the CV may be attached to an application.
"""

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Config
from app.models import CvFile, DriveFile
from app.search.sources import new_client
from app.services.cv_store import CvTooLargeError, base_cvs, set_base_cv, store_cv
from app.services.drive import DriveError, DriveFolder, DriveItem, parse_key
from app.services.extraction import ExtractionError, UnsupportedFileError
from app.services.settings import get_setting, set_setting

BASE_WORDS = {
    "systems": ("low level", "embedded", "system"),
    "netsec": ("network", "cyber", "security"),
}
_lock = threading.Lock()


@dataclass
class SyncResult:
    matching: int = 0
    skipped: int = 0  # files in the folder that were left alone
    updated: int = 0
    problems: list[str] = field(default_factory=list)


def key_path(config: Config) -> Path:
    return config.resolved_data_dir / "google-drive.json"


def is_connected(config: Config) -> bool:
    return bool(config.drive_cv_folder_id.strip()) and key_path(config).exists()


def plain(name: str) -> str:
    return " ".join(re.sub(r"[_\-]+", " ", name).lower().split())


def is_wanted(item: DriveItem, name_part: str) -> bool:
    return (item.name.lower().endswith((".pdf", ".docx")) and not item.name.startswith("~")
            and plain(name_part) in plain(item.name))


def sync_drive(session: Session, config: Config, http_client: Callable[[], httpx.Client] = new_client) -> SyncResult:
    """Bring the local copies up to date. Raises DriveError if the folder can't be read."""
    if not is_connected(config):
        raise DriveError("Google Drive is not connected.")
    key = parse_key(key_path(config).read_text(encoding="utf-8"))
    with _lock, http_client() as http:
        folder = DriveFolder(key, config.drive_cv_folder_id.strip(), http)
        return _sync(session, config, folder)


def _sync(session: Session, config: Config, folder: DriveFolder) -> SyncResult:
    items = folder.list()
    # Oldest first, so the newest CV also gets the newest row.
    wanted = sorted((i for i in items if is_wanted(i, config.drive_cv_name)), key=lambda i: i.modified)
    result = SyncResult(matching=len(wanted), skipped=len(items) - len(wanted))
    known = {row.id: row for row in session.scalars(select(DriveFile))}
    for item in wanted:
        row = known.pop(item.id, None)
        if row is None:
            row = DriveFile(id=item.id)
            session.add(row)
        row.name, row.folder, row.modified = item.name[:300], item.folder[:300], item.modified
        if row.md5 != item.md5:
            try:
                if item.size > config.max_upload_bytes:
                    raise CvTooLargeError(f"The file is larger than {config.max_upload_mb} MB.")
                cv_file, _ = store_cv(session, config.resolved_data_dir, item.name, folder.content(item),
                                      config.max_upload_bytes)
                row.cv_file_id, row.error = cv_file.id, None
                cv_file.modified = max(cv_file.modified or "", item.modified)
                result.updated += 1
            except (UnsupportedFileError, ExtractionError, CvTooLargeError) as exc:
                row.error = str(exc)  # an older good copy stays in use
            row.md5 = item.md5  # a file that can't be read is not downloaded again until it changes
            session.commit()
        if row.error:
            result.problems.append(f"{item.name}: {row.error}")
    for row in known.values():  # no longer in the folder, or no longer matching
        session.delete(row)
    session.flush()
    _update_base_cvs(session)
    session.commit()
    return result


def _update_base_cvs(session: Session) -> None:
    chosen = dict(get_setting(session, "drive_base"))
    current = base_cvs(session)
    files = drive_files(session)
    for role, words in BASE_WORDS.items():
        if role not in chosen and role not in current:
            match = next((f for f in files if _is_base(f) and any(w in plain(f.name) for w in words)
                          and f.id not in chosen.values()), None)
            if match:
                chosen[role] = match.id
        file = next((f for f in files if f.id == chosen.get(role)), None)
        if file is not None:
            cv_file = session.get(CvFile, file.cv_file_id)
            if cv_file is not None and cv_file.base_role != role:
                set_base_cv(session, role, cv_file)
    set_setting(session, "drive_base", chosen)


def _is_base(file: DriveFile) -> bool:
    return "base" in plain(f"{file.folder} {file.name}").split()


def drive_files(session: Session) -> list[DriveFile]:
    """The usable files, newest first."""
    return list(session.scalars(select(DriveFile).where(DriveFile.cv_file_id.is_not(None))
                                .join(CvFile, CvFile.id == DriveFile.cv_file_id).where(CvFile.generated.is_(False))
                                .order_by(DriveFile.modified.desc(), DriveFile.name)))


def choose_base(session: Session, role: str, file: DriveFile) -> None:
    """Use a Drive file as a base CV from now on, including its later versions."""
    chosen = {r: i for r, i in get_setting(session, "drive_base").items() if i != file.id}
    set_setting(session, "drive_base", {**chosen, role: file.id})
    cv_file = session.get(CvFile, file.cv_file_id)
    if cv_file is not None:
        set_base_cv(session, role, cv_file)


def forget_base(session: Session, role: str) -> None:
    """A CV was uploaded by hand for this role, so Drive no longer decides."""
    set_setting(session, "drive_base", {r: i for r, i in get_setting(session, "drive_base").items() if r != role})
