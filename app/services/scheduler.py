"""Runs the job scan at the times in the settings (Israel time), inside the app process.

A scan is due when the latest scheduled time has passed and no scheduled scan
has started since. So a restart doesn't repeat a scan, and a scan missed while
the server was off runs when it is back, up to CATCH_UP_HOURS late.
"""

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import ScanRun
from app.services.job_scan import JobScanner
from app.services.settings import job_scan_settings
from app.timeutil import LOCAL_TZ, utcnow

log = logging.getLogger(__name__)
CHECK_SECONDS = 30
CATCH_UP_HOURS = 6


def latest_slot(now: datetime, times: list[str]) -> datetime | None:
    """The most recent scheduled moment at or before `now` (naive UTC in and out)."""
    today = now.replace(tzinfo=UTC).astimezone(LOCAL_TZ).date()
    slots = [
        datetime.combine(day, time.fromisoformat(value), LOCAL_TZ).astimezone(UTC).replace(tzinfo=None)
        for day in (today - timedelta(days=1), today) for value in times
    ]
    return max((slot for slot in slots if slot <= now), default=None)


def scan_due(session: Session, now: datetime) -> bool:
    settings = job_scan_settings(session)
    slot = latest_slot(now, settings["times"]) if settings["enabled"] else None
    if slot is None or now - slot > timedelta(hours=CATCH_UP_HOURS):
        return False
    last = session.scalar(select(func.max(ScanRun.started_at)).where(ScanRun.trigger == "schedule"))
    return last is None or last < slot


class ScanScheduler:
    def __init__(self, session_factory: Callable[[], Session], scanner: JobScanner) -> None:
        self._session_factory = session_factory
        self._scanner = scanner
        self._stop = threading.Event()
        # A daemon thread: a scan in progress must not hold up shutdown.
        self._thread = threading.Thread(target=self._loop, name="job-scan", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(CHECK_SECONDS):
            try:
                with self._session_factory() as session:
                    due = scan_due(session, utcnow())
                if due:
                    self._scanner.run("schedule")
            except Exception:
                log.exception("Scheduler check failed")
