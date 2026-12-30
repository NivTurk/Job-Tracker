"""One scan: collect postings, drop known ones, judge the rest, notify.

Nothing is lost when a step fails. A failed source is noted and the others go
on. If AI can't judge, title keywords decide. A message that couldn't be sent
is sent by the next scan, because `notified_at` is set only after sending.
"""

import logging
import threading
from collections.abc import Callable

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.client import AiClient
from app.models import Application, CvFile, JobLead, ScanRun
from app.search.ai import JobAiError, Verdict, judge, search_web
from app.search.filters import Preferences, is_candidate, is_early_career, is_target, keyword_score, load_preferences
from app.search.sources import SOURCES, Posting, SourceError, new_client, with_description
from app.services.cv_store import base_cvs
from app.services.drive import DriveError
from app.services.settings import job_scan_settings
from app.services.telegram import LEADS_PER_MESSAGE, TelegramError, TelegramNotifier, leads_message
from app.timeutil import utcnow

log = logging.getLogger(__name__)

# Bounds the API cost of one scan. The rest waits for the next one.
MAX_JUDGED_PER_SCAN = 60
BATCH_SIZE = 10


def reference_cv(session: Session) -> CvFile | None:
    """The CV postings are compared with: a base CV if one is set, else the newest upload."""
    for role in ("systems", "netsec"):
        cv = base_cvs(session).get(role)
        if cv is not None and cv.text_ok:
            return cv
    return session.scalar(select(CvFile).where(CvFile.text_ok.is_(True), CvFile.generated.is_(False))
                          .order_by(CvFile.id.desc()).limit(1))


def relevant_leads(session: Session, min_score: int):  # type: ignore[no-untyped-def]
    return (select(JobLead).where(JobLead.status == "new", JobLead.score >= min_score)
            .order_by(JobLead.score.desc(), JobLead.id.desc()))


class JobScanner:
    def __init__(self, session_factory: Callable[[], Session], ai_client: AiClient | None,
                 notifier: TelegramNotifier | None, base_url: str,
                 http_client: Callable[[], httpx.Client] = new_client,
                 refresh_cvs: Callable[[Session], object] | None = None) -> None:
        self._session_factory = session_factory
        self._ai = ai_client
        self._notifier = notifier
        self._base_url = base_url
        self._http_client = http_client
        self._refresh_cvs = refresh_cvs
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._lock.locked()

    @property
    def can_notify(self) -> bool:
        return self._notifier is not None

    def run(self, trigger: str) -> bool:
        """Run a scan. False if one is already running."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            with self._session_factory() as session:
                self._scan(session, trigger)
        except Exception:
            log.exception("Job scan failed")
        finally:
            self._lock.release()
        return True

    def _scan(self, session: Session, trigger: str) -> None:
        run = ScanRun(trigger=trigger)
        session.add(run)
        session.commit()
        problems: list[str] = []
        try:
            if self._refresh_cvs is not None:
                try:
                    self._refresh_cvs(session)
                except DriveError as exc:
                    session.rollback()
                    problems.append(f"Google Drive: {exc} The CV copied last time was used.")
            settings = job_scan_settings(session)
            prefs = load_preferences(session)
            with self._http_client() as http:
                postings, all_failed = self._collect(session, http, prefs, settings["web_search"], problems)
                run.fetched = len(postings)
                candidates = self._new_candidates(session, postings, prefs)
                run.waiting = max(0, len(candidates) - MAX_JUDGED_PER_SCAN)
                session.commit()
                self._judge_and_store(session, http, prefs, candidates[:MAX_JUDGED_PER_SCAN],
                                      settings["min_score"], run, problems)
            self._notify(session, settings["min_score"], run, problems, all_failed)
        except Exception as exc:
            session.rollback()
            problems.append(f"The scan stopped: {type(exc).__name__}")
            raise
        finally:
            run.problems = "\n".join(problems)
            run.finished_at = utcnow()
            session.commit()

    def _collect(self, session: Session, http: httpx.Client, prefs: Preferences, web_search: bool,
                 problems: list[str]) -> tuple[list[Posting], bool]:
        postings: list[Posting] = []
        failed = 0
        for name, fetch in SOURCES.items():
            try:
                postings += fetch(http)
            except SourceError as exc:
                failed += 1
                problems.append(f"{name}: {exc}")
        if web_search and self._ai is not None:
            try:
                postings += search_web(session, self._ai, prefs)
            except JobAiError as exc:
                problems.append(f"Web search: {exc}")
        return postings, failed == len(SOURCES) and not postings

    def _new_candidates(self, session: Session, postings: list[Posting], prefs: Preferences) -> list[Posting]:
        seen = set(session.scalars(select(JobLead.dedupe_key)))
        # Jobs already in the tracker don't need an alert.
        seen |= {f"{a.company.name_norm}|{a.title_norm}" for a in session.scalars(select(Application))}
        fresh: list[Posting] = []
        for posting in postings:
            if posting.dedupe_key not in seen and is_candidate(posting, prefs):
                seen.add(posting.dedupe_key)
                fresh.append(posting)
        fresh.sort(key=lambda p: (is_early_career(p), is_target(p, prefs)), reverse=True)
        return fresh

    def _judge_and_store(self, session: Session, http: httpx.Client, prefs: Preferences, candidates: list[Posting],
                         min_score: int, run: ScanRun, problems: list[str]) -> None:
        cv = reference_cv(session)
        use_ai = self._ai is not None and cv is not None
        if self._ai is None:
            problems.append("AI is off, so jobs were picked by title keywords only.")
        elif cv is None:
            problems.append("No CV uploaded, so jobs were picked by title keywords only.")
        for start in range(0, len(candidates), BATCH_SIZE):
            batch = [with_description(posting, http) for posting in candidates[start:start + BATCH_SIZE]]
            verdicts: dict[int, Verdict] = {}
            if use_ai:
                try:
                    verdicts = judge(session, self._ai, prefs, cv.text, batch)  # type: ignore[arg-type, union-attr]
                except JobAiError as exc:
                    problems.append(f"AI check failed, title keywords used instead: {exc}")
                    use_ai = False  # the next batches would most likely fail the same way
            for index, posting in enumerate(batch):
                verdict = verdicts.get(index)
                score = verdict.score if verdict else keyword_score(posting, prefs)
                session.add(JobLead(
                    dedupe_key=posting.dedupe_key, source=posting.source, company=posting.company[:200],
                    title=posting.title[:300], location=posting.location[:200], url=posting.url[:2000],
                    jd_text=posting.text, score=score, judged_by="ai" if verdict else "keywords",
                    reason=verdict.reason if verdict else "נבחרה לפי מילות מפתח בכותרת, בלי בדיקת AI.",
                ))
                run.judged += 1
                run.relevant += score >= min_score
            session.commit()

    def _notify(self, session: Session, min_score: int, run: ScanRun, problems: list[str], all_failed: bool) -> None:
        if self._notifier is None:
            problems.append("Telegram is not set up, so no message was sent.")
            return
        leads = list(session.scalars(relevant_leads(session, min_score).where(JobLead.notified_at.is_(None))))
        try:
            for start in range(0, len(leads), LEADS_PER_MESSAGE):
                chunk = leads[start:start + LEADS_PER_MESSAGE]
                self._notifier.send(leads_message(chunk, self._base_url))
                for lead in chunk:
                    lead.notified_at = utcnow()
                run.notified += len(chunk)
                session.commit()
            if all_failed:
                self._notifier.send("סריקת המשרות נכשלה: אף מקור לא ענה. הסריקה הבאה תנסה שוב.")
        except TelegramError as exc:
            problems.append(str(exc))
