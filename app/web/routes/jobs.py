"""Jobs page: openings found by the scans, and the scan settings."""

import re

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import JobLead, ScanRun, Stage
from app.services.applications import ApplicationInput, create_application
from app.services.job_scan import JobScanner, reference_cv, relevant_leads
from app.services.settings import get_setting, job_scan_settings, set_setting
from app.web.routes.common import get_ai_client, get_config_from
from app.web.templating import templates

router = APIRouter()
_TIME_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def _scanner(request: Request) -> JobScanner:
    return request.app.state.job_scanner


def _render(request: Request, db: Session, message: str | None = None, error: str | None = None,
            status_code: int = 200) -> Response:
    settings = job_scan_settings(db)
    scanner = _scanner(request)
    return templates.TemplateResponse(request, "jobs.html", {
        "leads": list(db.scalars(relevant_leads(db, settings["min_score"]).limit(200))),
        "runs": list(db.scalars(select(ScanRun).order_by(ScanRun.id.desc()).limit(6))),
        "scan": settings,
        "running": scanner.running,
        "can_notify": scanner.can_notify,
        "scheduler_on": get_config_from(request).job_scan_enabled,
        "ai_on": get_ai_client(request) is not None,
        "cv": reference_cv(db),
        "message": message,
        "error": error,
    }, status_code=status_code)


@router.get("/jobs", response_class=HTMLResponse)
def jobs_page(request: Request, db: Session = Depends(get_db), done: str = "") -> Response:
    messages = {"saved": "Settings saved.", "started": "Scan started. It can take a few minutes; reload to see results."}
    return _render(request, db, message=messages.get(done))


@router.post("/jobs/scan")
def scan_now(request: Request, background: BackgroundTasks) -> RedirectResponse:
    background.add_task(_scanner(request).run, "manual")
    return RedirectResponse("/jobs?done=started", status_code=303)


@router.post("/jobs/settings", response_class=HTMLResponse)
async def save_scan_settings(request: Request, db: Session = Depends(get_db)) -> Response:
    form = await request.form()
    times = sorted({part for part in re.split(r"[\s,]+", str(form.get("times") or "")) if part})
    raw_score = str(form.get("min_score") or "")
    if not times or len(times) > 6 or not all(_TIME_RE.fullmatch(value) for value in times):
        return _render(request, db, error="Write 1 to 6 scan times as HH:MM, such as 08:00, 18:00.", status_code=422)
    if not raw_score.isascii() or not raw_score.isdigit() or int(raw_score) > 100:
        return _render(request, db, error="The minimum score must be a whole number from 0 to 100.", status_code=422)
    set_setting(db, "job_scan", {
        **get_setting(db, "job_scan"),
        "enabled": form.get("enabled") == "1", "web_search": form.get("web_search") == "1",
        "times": times, "min_score": int(raw_score),
    })
    db.commit()
    return RedirectResponse("/jobs?done=saved", status_code=303)


def _lead_or_404(db: Session, lead_id: int) -> JobLead:
    lead = db.get(JobLead, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return lead


@router.post("/jobs/{lead_id}/track")
def track(lead_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    lead = _lead_or_404(db, lead_id)
    if lead.application_id is None:
        application = create_application(db, ApplicationInput(
            company=lead.company, title=lead.title, location=lead.location, source="search", jd_url=lead.url,
            jd_text=lead.jd_text, jd_fetch_status="fetched" if lead.jd_text else "manual",
            notes=lead.reason, initial_stage=Stage.SAVED,
        ))
        lead.application_id = application.id
    lead.status = "tracked"
    db.commit()
    return RedirectResponse(f"/applications/{lead.application_id}", status_code=303)


@router.post("/jobs/{lead_id}/dismiss")
def dismiss(lead_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    _lead_or_404(db, lead_id).status = "dismissed"
    db.commit()
    return RedirectResponse("/jobs", status_code=303)
