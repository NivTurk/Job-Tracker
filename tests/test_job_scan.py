"""Job scan: sources, filtering, judging, notifying, schedule. No network."""

import json
import re
from datetime import datetime, timedelta

import httpx
import httpx2
import pytest
from sqlalchemy import select

import app.services.job_scan as job_scan
from app.ai.client import AiApiError, AiResponse, ClaudeClient
from app.models import AiCall, Application, CvFile, JobLead, ScanRun
from app.search import sources
from app.search.ai import _last_json_array, search_web
from app.search.filters import is_candidate, keyword_score, load_preferences
from app.search.sources import Posting, SourceError, clean_url
from app.services.applications import ApplicationInput, create_application
from app.services.job_scan import JobScanner
from app.services.scheduler import latest_slot, scan_due
from app.services.settings import set_setting
from app.services.telegram import LEADS_PER_MESSAGE, TelegramError, TelegramNotifier, leads_message
from app.telegram_setup import find_chat, update_env
from app.timeutil import today_local

JOB = Posting("Techmap", "NVIDIA", "Firmware Student", "https://example.com/1", "Yokneam", "Student")
OTHER = Posting("Techmap", "Acme", "Junior Embedded Engineer", "https://example.com/2", "Haifa", "Engineer")


class FakeNotifier:
    def __init__(self):
        self.sent, self.fail = [], False

    def send(self, html):
        if self.fail:
            raise TelegramError("Telegram could not be reached (ConnectError)")
        self.sent.append(html)


class FakeAi:
    model = "claude-sonnet-5-5"

    def __init__(self, scores=(), error=None, search=None):
        self.scores, self.error, self.search_reply, self.prompts = scores, error, search, []

    def complete(self, system, messages, schema, max_tokens):
        self.prompts.append(messages[0]["content"])
        if self.error:
            raise self.error
        results = [{"id": i, "score": s, "reason": f"סיבה {i}"} for i, s in enumerate(self.scores)]
        return AiResponse(json.dumps({"results": results}), "end_turn", self.model, 100, 10)

    def search(self, system, prompt, max_tokens, max_searches):
        return self.search_reply or AiResponse("[]", "end_turn", self.model, 1, 1)


@pytest.fixture
def scan(session, monkeypatch):
    session.add(CvFile(sha256="a", original_name="cv.pdf", stored_path="x", mime_type="x", size_bytes=1,
                       text="MY CV TEXT", text_ok=True, format_report={}))
    session.commit()
    notifier = FakeNotifier()

    def run(postings, ai=None, source=None):
        monkeypatch.setattr(job_scan, "SOURCES", {"Test": source or (lambda _http: list(postings))})
        scanner = JobScanner(lambda: session, ai, notifier, "http://app",
                             lambda: httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(404))))
        assert scanner.run("schedule")
        return session.scalars(select(ScanRun).order_by(ScanRun.id.desc())).first()

    run.notifier = notifier
    return run


def test_relevant_job_is_sent_once(session, scan):
    ai = FakeAi([90, 30])
    run = scan([JOB, OTHER], ai)
    assert (run.judged, run.relevant, run.notified) == (2, 1, 1)
    assert "MY CV TEXT" in ai.prompts[0]
    assert "Firmware Student" in scan.notifier.sent[0] and "Junior Embedded" not in scan.notifier.sent[0]
    run = scan([JOB, OTHER], ai)
    assert (run.judged, run.notified, len(scan.notifier.sent), len(ai.prompts)) == (0, 0, 1, 1)


def test_failed_message_is_sent_by_the_next_scan(session, scan):
    scan.notifier.fail = True
    run = scan([JOB], FakeAi([90]))
    assert run.notified == 0 and "could not be reached" in run.problems
    scan.notifier.fail = False
    assert scan([JOB], FakeAi()).notified == 1


def test_ai_failure_falls_back_to_keywords(session, scan):
    run = scan([JOB], FakeAi(error=AiApiError("api_error", "The API key was rejected.")))
    lead = session.scalar(select(JobLead))
    assert lead.judged_by == "keywords" and run.notified == 1
    assert "key was rejected" in run.problems
    assert "api_error" in session.scalars(select(AiCall.outcome)).all()


def test_all_sources_down_sends_a_notice(scan):
    def broken(_http):
        raise SourceError("HTTP 500")
    run = scan([], source=broken)
    assert "Test: HTTP 500" in run.problems and len(scan.notifier.sent) == 1


def test_tracked_applications_are_skipped(session, scan):
    create_application(session, ApplicationInput(company="NVIDIA Ltd", title="Firmware student"))
    session.commit()
    assert scan([JOB], FakeAi([90])).judged == 0


def test_scan_limit_leaves_the_rest_for_next_time(scan, monkeypatch):
    monkeypatch.setattr(job_scan, "MAX_JUDGED_PER_SCAN", 1)
    run = scan([OTHER, JOB], FakeAi([10]))
    assert (run.judged, run.waiting) == (1, 1)
    assert scan([OTHER, JOB], FakeAi([10])).waiting == 0


@pytest.mark.parametrize(("title", "level", "company", "wanted"), [
    ("Senior Firmware Engineer", "Engineer", "NVIDIA", False),
    ("Embedded Team Leader", "Engineer", "Acme", False),
    ("Low-Level Developer", "", "Acme", True),
    ("System Engineer", "Engineer", "Acme", True),
    ("Software Engineer", "Engineer", "Acme", False),
    ("Software Engineer", "Engineer", "Check Point Software Technologies", True),
    ("סטודנט לפיתוח תוכנה", "", "Acme", True),
    ("Firmware Engineer", "Manager", "Acme", False),
])
def test_title_filter(session, title, level, company, wanted):
    posting = Posting("x", company, title, "https://e.com", level=level)
    assert is_candidate(posting, load_preferences(session)) is wanted


def test_keyword_score_needs_an_early_career_title(session):
    prefs = load_preferences(session)
    assert keyword_score(JOB, prefs) >= 70
    assert keyword_score(Posting("x", "NVIDIA", "Firmware Engineer", "https://e.com"), prefs) < 70


def test_web_search_keeps_only_links_the_tool_returned(session):
    reply = AiResponse(
        'Found these:\n[{"company":"A","title":"T","location":"","url":"https://real.example/1?utm_source=x"},'
        '{"company":"B","title":"T","location":"","url":"https://invented.example/2"}]',
        "end_turn", "claude-sonnet-5-5", 1000, 100, 0, 0, web_searches=2, source_urls=["https://real.example/1"])
    found = search_web(session, FakeAi(search=reply), load_preferences(session))
    assert [p.url for p in found] == ["https://real.example/1"]
    assert float(session.scalar(select(AiCall.est_cost_usd))) == pytest.approx(0.023)


def test_last_json_array():
    assert _last_json_array('see [1] below\n```json\n[{"a": [1]}]\n```') == [{"a": [1]}]
    assert _last_json_array("nothing") is None
    assert _last_json_array('[{"a": 1}]\n\nSources:\n- [x](https://a.com) [2]') == [{"a": 1}]
    assert _last_json_array("Found nothing: []") == []


def test_clean_url():
    assert clean_url("https://a.com/x?id=1&utm_source=t#f") == "https://a.com/x?id=1"
    assert clean_url("javascript:alert(1)") == ""


def test_techmap_skips_old_rows():
    fresh, old = today_local().isoformat(), (today_local() - timedelta(days=90)).isoformat()
    text = ('\ufeff"company","category","size","title","level","city","url","updated"\n'
            f'"A","","","New","Engineer","חיפה","https://a.com/1","{fresh}"\n'
            f'"A","","","Old","Engineer","","https://a.com/2","{old}"\n')
    client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=text.encode())))
    postings = sources.techmap(client)
    assert {p.title for p in postings} == {"New"} and postings[0].location == "חיפה"


def test_unknown_sites_are_not_fetched():
    def refuse(_request):
        raise AssertionError("must not be fetched")
    client = httpx.Client(transport=httpx.MockTransport(refuse))
    for url in ("https://il.linkedin.com/jobs/view/1", "http://192.168.0.1/", "https://evilcomeet.com/x"):
        posting = Posting("x", "A", "T", url)
        assert sources.with_description(posting, client) == posting


def test_schedule_uses_israel_time(session):
    # 1 January, UTC+2: 08:00 in Israel is 06:00 UTC.
    assert latest_slot(datetime(2027, 1, 1, 7), ["08:00", "18:00"]) == datetime(2027, 1, 1, 6)
    assert latest_slot(datetime(2027, 1, 1, 5), ["08:00", "18:00"]) == datetime(2026, 12, 31, 16)
    # July, UTC+3.
    assert latest_slot(datetime(2027, 7, 1, 7), ["08:00"]) == datetime(2027, 7, 1, 5)

    now = datetime(2027, 1, 1, 6, 1)
    assert scan_due(session, now)
    session.add(ScanRun(trigger="manual", started_at=now))
    session.flush()
    assert scan_due(session, now)
    session.add(ScanRun(trigger="schedule", started_at=now))
    session.flush()
    assert not scan_due(session, now)
    assert scan_due(session, datetime(2027, 1, 1, 16, 1))
    assert not scan_due(session, datetime(2027, 1, 2, 13))  # more than 6 hours late
    set_setting(session, "job_scan", {"enabled": False})
    session.flush()
    assert not scan_due(session, datetime(2027, 1, 1, 16, 1))


def test_message_is_escaped_and_token_never_leaks():
    lead = JobLead(title="<b>C++ & C</b>", company="A<", location="", url='https://a.com/"x', reason="r", score=80)
    text = leads_message([lead], "http://app/")
    assert "&lt;b&gt;C++ &amp; C" in text and "&quot;x" in text and "http://app/jobs" in text

    def down(request):
        raise httpx.ConnectError(str(request.url))
    client = httpx.Client(transport=httpx.MockTransport(down))
    with pytest.raises(TelegramError) as error:
        TelegramNotifier("SECRET", "1", client).send("hi")
    assert "SECRET" not in str(error.value)


def test_full_message_fits_telegram_limit():
    leads = [JobLead(title="t" * 300, company="c" * 200, location="l" * 200, url="https://a.com/" + "u" * 200,
                     reason="r" * 500, score=80)] * LEADS_PER_MESSAGE
    assert len(re.sub(r"<[^>]+>", "", leads_message(leads, "http://app"))) < 4096


def test_telegram_setup_helpers(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# note\nPORT=8000\nTELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
    update_env(env, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "5"})
    assert env.read_text(encoding="utf-8").splitlines() == ["# note", "PORT=8000", "TELEGRAM_BOT_TOKEN=t", "TELEGRAM_CHAT_ID=5"]
    updates = [{"message": {"text": "hello", "chat": {"id": 1, "type": "private"}}},
               {"message": {"text": "123456", "chat": {"id": 2, "type": "private"}}}]
    assert find_chat(updates, "123456") == "2"
    assert find_chat(updates, "999999") is None


def test_claude_search_request_and_pause(monkeypatch):
    bodies = []
    result = {"type": "web_search_result", "url": "https://j.example/1", "title": "t", "encrypted_content": "e",
              "page_age": None}

    def handler(request):
        bodies.append(json.loads(request.content))
        first = len(bodies) == 1
        content = [{"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "q"}},
                   {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": [result]}] if first \
            else [{"type": "text", "text": "[]"}]
        return httpx2.Response(200, json={
            "id": "msg", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5", "content": content,
            "stop_reason": "pause_turn" if first else "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5, "server_tool_use": {"web_search_requests": 1}}})

    client = ClaudeClient("k", http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    reply = client.search("s", "p", 100, 4)
    assert reply.text == "[]" and reply.source_urls == ["https://j.example/1"] and reply.web_searches == 2
    assert bodies[0]["tools"][0]["max_uses"] == 4 and bodies[1]["messages"][1]["role"] == "assistant"


def test_jobs_page_track_dismiss_and_settings(client):
    with client.app.state.session_factory() as db:
        for index in (1, 2):
            db.add(JobLead(dedupe_key=str(index), source="Techmap", company="Acme", title=f"Role {index}",
                           url="https://a.com", score=80, reason="סיבה", judged_by="ai", jd_text="JD"))
        db.commit()
    assert "Role 1" in client.get("/jobs").text
    page = client.post("/jobs/1/track")
    assert page.status_code == 200 and "Role 1" in page.text
    client.post("/jobs/2/dismiss")
    assert "No open suggestions" in client.get("/jobs").text
    with client.app.state.session_factory() as db:
        assert db.scalar(select(Application)).source == "search"
    assert client.post("/jobs/settings", data={"times": "8am", "min_score": "70"}).status_code == 422
    client.post("/jobs/settings", data={"times": "07:30, 19:00", "min_score": "80", "enabled": "1"})
    assert "07:30, 19:00" in client.get("/jobs").text
    assert client.post("/jobs/99/dismiss").status_code == 404


def test_migrations_match_models(client):
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from app.db import Base
    with client.app.state.session_factory() as db:
        assert compare_metadata(MigrationContext.configure(db.connection()), Base.metadata) == []


def test_nvidia_rate_limit_keeps_pages_already_read(monkeypatch):
    monkeypatch.setattr(sources, "WORKDAY_PAUSE_SECONDS", 0)
    page = {"jobPostings": [{"title": f"Job {i}", "externalPath": f"/job/{i}"} for i in range(20)]}
    replies = [httpx.Response(200, json=page), httpx.Response(429)]
    client = httpx.Client(transport=httpx.MockTransport(lambda _r: replies.pop(0)))
    assert len(sources.nvidia(client)) == 20
    replies.append(httpx.Response(429))
    with pytest.raises(SourceError, match="too many requests"):
        sources.nvidia(client)
