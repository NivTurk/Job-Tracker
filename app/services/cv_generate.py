"""Creates a CV tailored to one application, in the background, and saves it to Google Drive."""

import logging
import re
import threading
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.client import AiApiError, AiClient
from app.config import Config
from app.cvgen.content import (
    GENERATE_VERSION, MAX_TOKENS, SCHEMA, SYSTEM_PROMPT, Checked, DraftError, Source, build_prompt, check, correction,
    parse,
)
from app.cvgen.document import Rendered, render_one_page
from app.models import Application, CvFile, GeneratedCv
from app.scoring.matching import load_lexicon
from app.search.ai import log_call
from app.services.ai_scores import run_score
from app.services.cv_store import attach_cv, store_cv
from app.services.drive_save import DriveSaver, SaveError
from app.services.drive_sync import plain
from app.services.settings import ai_auto_score

log = logging.getLogger(__name__)
MAX_SOURCES = 8
MIN_JD_CHARS = 100


def cv_date(cv: CvFile) -> str:
    """When this version was last edited; for uploads, when it was uploaded."""
    return cv.modified or cv.uploaded_at.isoformat()


def file_name(name: str, company: str, title: str) -> str:
    """'Niv Turk CV {company} {title}', without characters that file systems refuse."""
    text = f"{name.title()} CV {company} {title or ''}"
    return " ".join(re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", text).split())[:150].rstrip(". ")


def pick_sources(session: Session, jd_text: str, name_part: str = "") -> list[CvFile]:
    """The newest CV first, then the ones that share the most skills with the job, without near copies.

    Only files whose name contains name_part, so another person's CV never becomes a source.
    """
    cvs = [cv for cv in session.scalars(select(CvFile).where(CvFile.text_ok.is_(True), CvFile.generated.is_(False)))
           if plain(name_part) in plain(cv.original_name)]
    cvs.sort(key=cv_date, reverse=True)
    distinct: list[tuple[CvFile, set[str]]] = []
    for cv in cvs:
        words = set(re.findall(r"\w+", cv.text.lower()))
        if all(len(words & other) < 0.9 * len(words | other) for _, other in distinct):
            distinct.append((cv, words))
    if not distinct:
        return []
    lexicon = load_lexicon()
    wanted = set(lexicon.find(jd_text))
    newest, *rest = [cv for cv, _ in distinct]
    rest.sort(key=lambda cv: len(wanted & set(lexicon.find(cv.text))), reverse=True)  # stable: ties stay newest first
    return [newest, *rest[: MAX_SOURCES - 1]]


class CvGenerator:
    def __init__(self, session_factory: Callable[[], Session], client: AiClient, config: Config,
                 saver: Callable[[], DriveSaver | None],
                 render: Callable[..., Rendered] = render_one_page) -> None:
        self._session_factory, self._client, self._config = session_factory, client, config
        self._saver, self._render = saver, render
        self._lock = threading.Lock()

    def start(self, session: Session, application: Application) -> GeneratedCv | None:
        """Add a running row; the caller commits and then calls run(). None if one is running already."""
        with self._lock:
            running = session.scalar(select(GeneratedCv.id).where(
                GeneratedCv.application_id == application.id, GeneratedCv.status == "running"))
            if running is not None:
                return None
            row = GeneratedCv(application_id=application.id, status="running", report={})
            session.add(row)
            session.commit()
            return row

    def run(self, generated_id: int) -> None:
        with self._session_factory() as session:
            row = session.get(GeneratedCv, generated_id)
            application = session.get(Application, row.application_id) if row else None
            if row is None or application is None:
                return
            try:
                cv_file = self._generate(session, row, application)
                row.status = "ok"
                session.commit()
            except (DraftError, AiApiError) as exc:
                session.rollback()
                row.status, row.error = "failed", str(exc)
                session.commit()
                return
            except Exception as exc:
                log.exception("CV generation failed for application %s", row.application_id)
                session.rollback()
                row.status, row.error = "failed", f"Unexpected error: {type(exc).__name__}"
                session.commit()
                return
            try:
                if ai_auto_score(session):
                    run_score(session, self._client, application, cv_file)
                    session.commit()
            except Exception:
                log.exception("Scoring the generated CV failed")
                session.rollback()

    def _generate(self, session: Session, row: GeneratedCv, application: Application) -> CvFile:
        if len(application.jd_text.strip()) < MIN_JD_CHARS:
            raise DraftError("The job description is missing or too short. Paste it first (Edit).")
        files = pick_sources(session, application.jd_text, self._config.drive_cv_name)
        if not files:
            raise DraftError("There is no CV to work from. Connect Google Drive or upload one.")
        sources = [Source(cv.original_name, cv_date(cv), cv.text) for cv in files]
        session.commit()  # don't hold a transaction open during the long calls
        checked = self._write(session, application, sources)
        rendered = self._render(checked.draft)

        draft = checked.draft
        name = file_name(draft.name, application.company.name, application.title)
        stored = []
        for kind, data in (("docx", rendered.docx), ("pdf", rendered.pdf)):
            if data is not None:
                cv_file, _ = store_cv(session, self._config.resolved_data_dir, f"{name}.{kind}", data,
                                      self._config.max_upload_bytes)
                cv_file.generated = True
                stored.append((cv_file, data))
        row.docx_file_id = stored[0][0].id
        main = stored[-1][0]  # the PDF if there is one
        row.cv_file_id = main.id
        row.report = {
            "changes": [change.model_dump() for change in draft.changes], "gaps": draft.gaps, "issues": draft.issues,
            "removed": checked.removed, "trimmed": rendered.trimmed, "pages": rendered.pages,
            "sources": [f"{source.name} ({source.date[:10]})" for source in sources],
        }
        first = not application.cv_versions
        attach_cv(session, application, main, "Created for this job", make_sent=first)
        session.commit()

        saver = self._saver()
        if saver is not None:
            try:
                row.drive_url = saver.save(name, [(cv.original_name.rsplit(".", 1)[1], cv.mime_type, data)
                                                  for cv, data in stored])
            except SaveError as exc:
                row.drive_error = str(exc)
            session.commit()
        return main

    def _write(self, session: Session, application: Application, sources: list[Source]) -> Checked:
        first = {"role": "user", "content": build_prompt(application.title, application.company.name,
                                                         application.jd_text, sources)}
        messages = [first]
        for attempt in (1, 2):
            try:
                response = self._client.complete(SYSTEM_PROMPT, messages, SCHEMA, MAX_TOKENS)
            except AiApiError as exc:
                log_call(session, "cv_generate", GENERATE_VERSION, self._client.model, exc.outcome, error=exc)
                raise
            try:
                if response.stop_reason != "end_turn":
                    raise DraftError(f"Claude stopped early ({response.stop_reason}).")
                checked = check(parse(response.text), sources)
            except DraftError:
                log_call(session, "cv_generate", GENERATE_VERSION, self._client.model, "invalid_json", response)
                if attempt == 2:
                    raise
                continue
            clean = not checked.wrong and not checked.removed
            log_call(session, "cv_generate", GENERATE_VERSION, self._client.model,
                     "ok" if clean else "unsupported", response)
            if clean:
                return checked
            if attempt == 2:
                if checked.wrong:
                    raise DraftError("The CV was not created, because facts did not match your newest CV: "
                                     + "; ".join(checked.wrong))
                return checked  # without the unsupported lines, which are listed in the report
            messages = [first, {"role": "assistant", "content": response.text},
                        {"role": "user", "content": correction(checked)}]
        raise AssertionError("unreachable")  # pragma: no cover


def fail_interrupted(session: Session) -> None:
    """After a restart nothing is running any more."""
    for row in session.scalars(select(GeneratedCv).where(GeneratedCv.status == "running")):
        row.status, row.error = "failed", "The app restarted while this was running. Try again."
    session.commit()


def latest_generated(session: Session, application_id: int) -> GeneratedCv | None:
    return session.scalar(select(GeneratedCv).where(GeneratedCv.application_id == application_id)
                          .order_by(GeneratedCv.id.desc()).limit(1))
