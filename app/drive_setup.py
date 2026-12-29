"""Connect the CV folder in Google Drive. The service account's key file goes to stdin:

    python -m app.drive_setup --folder FOLDER_ID --name "Your Name" < key.json

Checks that the key can read the folder before saving anything, then copies the CVs.
Only files whose name contains --name are downloaded.
"""

import argparse
import os
import sys

from app.config import PROJECT_ROOT, get_config
from app.db import make_engine, make_session_factory
from app.main import run_migrations
from app.search.sources import new_client
from app.services.cv_store import base_cvs
from app.services.drive import DriveError, DriveFolder, parse_key
from app.services.drive_sync import key_path, sync_drive
from app.telegram_setup import update_env


def main() -> int:
    config = get_config()
    parser = argparse.ArgumentParser()
    parser.add_argument("--folder", default=config.drive_cv_folder_id)
    parser.add_argument("--name", default=config.drive_cv_name)
    args = parser.parse_args()
    try:
        text = sys.stdin.buffer.read().decode("utf-8-sig", errors="replace").strip()
        key = parse_key(text)
        with new_client() as http:
            DriveFolder(key, args.folder, http).list()
        path = key_path(config)
        config.ensure_dirs()
        temporary = path.with_suffix(".tmp")
        temporary.unlink(missing_ok=True)
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temporary, path)
        update_env(PROJECT_ROOT / ".env", {"DRIVE_CV_FOLDER_ID": args.folder, "DRIVE_CV_NAME": args.name})
        config = config.model_copy(update={"drive_cv_folder_id": args.folder, "drive_cv_name": args.name})
        run_migrations(config.database_url)
        with make_session_factory(make_engine(config.database_url))() as session:
            result = sync_drive(session, config)
            print(f"Connected. {result.matching} CVs copied, {result.skipped} other files left alone.")
            for role, cv in base_cvs(session).items():
                print(f"Base CV ({role}): {cv.original_name}")
            for problem in result.problems:
                print(f"Not usable: {problem}")
    except DriveError as exc:
        print(f"Not connected. {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
