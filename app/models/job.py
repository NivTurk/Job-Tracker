from datetime import datetime

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.timeutil import utcnow


class JobLead(Base):
    """An opening found by a scan. Low scores are kept too, so nothing is judged twice."""

    __tablename__ = "job_leads"

    id: Mapped[int] = mapped_column(primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(500), unique=True, index=True)
    source: Mapped[str] = mapped_column(String(64))
    company: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(300))
    location: Mapped[str] = mapped_column(String(200), default="")
    url: Mapped[str] = mapped_column(String(2000))
    jd_text: Mapped[str] = mapped_column(Text, default="")
    score: Mapped[int] = mapped_column(index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    judged_by: Mapped[str] = mapped_column(String(16))  # "ai" or "keywords"
    status: Mapped[str] = mapped_column(String(16), default="new", index=True)  # new, tracked, dismissed
    application_id: Mapped[int | None] = mapped_column(ForeignKey("applications.id", ondelete="SET NULL"))
    found_at: Mapped[datetime] = mapped_column(default=utcnow)
    notified_at: Mapped[datetime | None]


class ScanRun(Base):
    __tablename__ = "scan_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    finished_at: Mapped[datetime | None]
    trigger: Mapped[str] = mapped_column(String(16))  # "schedule" or "manual"
    fetched: Mapped[int] = mapped_column(default=0)
    judged: Mapped[int] = mapped_column(default=0)
    relevant: Mapped[int] = mapped_column(default=0)
    notified: Mapped[int] = mapped_column(default=0)
    waiting: Mapped[int] = mapped_column(default=0)  # over the per-scan limit, picked up next time
    problems: Mapped[str] = mapped_column(Text, default="")
