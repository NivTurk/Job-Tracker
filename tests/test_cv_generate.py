"""Creating a CV for one job. Claude and LibreOffice are replaced, everything else is real."""

import io
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from fake_ai import FakeAiClient, api_down, reply
from fastapi.testclient import TestClient
from helpers import make_docx, make_pdf, read_fixture
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_web import add_application

from app.config import Config
from app.cvgen.content import SCHEMA, DraftError, Source, build_prompt, check, parse
from app.cvgen.document import ROOMY, Rendered, RenderError, build_docx, render_one_page
from app.db import make_session_factory
from app.main import create_app
from app.models import Application, CvFile, GeneratedCv
from app.services.applications import ApplicationInput, create_application
from app.services.cv_generate import CvGenerator, fail_interrupted, file_name, latest_generated, pick_sources
from app.services.cv_store import store_cv
from app.services.drive_save import SaveError

OLD = """Niv Example
niv@example.com | 054-123-4567 | github.com/niv-example
Built a packet analyzer in Python with Scapy that parses TCP headers.
Wrote automated test scripts to verify the detection modules.
Built a two-pass assembler in C with a partner.
Open University of Israel - B.Sc. in Computer Science, GPA: 85/100. 2022-Present
Expected graduation: December 2026.
Ministry of Justice - Shift Manager. 2019-Present
Golani Reconnaissance Unit 2014-2017
Led sniper team training and equipment testing.
Kishorit Volunteer 2012-2014
Guided adults with special needs in daily tasks.
Skills: Python, C, Scapy, Git, Linux"""
NEW = OLD.replace("December 2026", "February 2027").replace("Wrote automated test scripts to verify the detection modules.\n", "")
SOURCES = [Source("new.docx", "2026-12-27", NEW), Source("old.docx", "2026-10-21", OLD)]


def line(text: str, evidence: str | None = None) -> dict[str, str]:
    return {"text": text, "evidence": evidence or text}


def payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": "NIV EXAMPLE",
        "headline": "Software QA | Computer Science Student",
        "contact": "niv@example.com | 054-123-4567 | github.com/niv-example",
        "summary": "Computer Science student, graduating February 2027, with Python and C on Linux.",
        "projects": [{"title": "Packet analyzer", "details": "Python, Scapy", "bullets": [
            line("Wrote automated tests for the detection modules.", "Wrote automated test scripts to verify the detection modules"),
            line("Built a packet analyzer in Python with Scapy."),
        ]}],
        "skills": [{"category": "Languages", "items": ["Python", "C"]}],
        "education": [{"title": "Open University of Israel - B.Sc. in Computer Science", "dates": "2022-Present",
                       "lines": ["GPA: 85/100. Expected graduation: February 2027."]}],
        "courses": [],
        "experience": [{"title": "Ministry of Justice - Shift Manager", "dates": "2019-Present", "bullets": []}],
        "military": [{"title": "Golani Reconnaissance Unit", "dates": "2014-2017",
                      "bullets": [line("Led sniper team training and equipment testing.")]}],
        "volunteer": [{"title": "Kishorit Volunteer", "dates": "2012-2014",
                       "bullets": [line("Guided adults with special needs in daily tasks.")]}],
        "languages": "Hebrew, English",
        "interests": [],
        "changes": [{"section": "Projects", "change": "tests first", "because": "QA role"}],
        "gaps": ["Perl"],
        "issues": [],
    }
    data.update(overrides)
    return data


def checked(**overrides: Any):  # type: ignore[no-untyped-def]
    return check(parse(reply(payload(**overrides)).text), SOURCES)


# --- Facts ----------------------------------------------------------------------------


def test_supported_draft_passes_and_may_use_an_older_cv() -> None:
    result = checked()
    assert result.wrong == [] and result.removed == []
    assert result.draft.projects[0].bullets[0].text.startswith("Wrote automated tests")


def test_dry_facts_come_from_the_newest_cv() -> None:
    education = [{"title": "Open University of Israel - B.Sc. in Computer Science", "dates": "2022-Present",
                  "lines": ["Expected graduation: December 2026."]}]
    assert any("december 2026" in problem for problem in checked(education=education).wrong)
    assert any("Summary" in p for p in checked(summary="Student graduating December 2026.").wrong)


@pytest.mark.parametrize(("change", "expected"), [
    ({"name": "Someone Else"}, "Name"),
    ({"contact": "other@example.com | 054-123-4567"}, "other@example.com"),
    ({"military": []}, "2014-2017"),
    ({"experience": [{"title": "Ministry of Justice - Shift Manager", "dates": "2018-Present", "bullets": []}]}, "2018"),
    ({"experience": [{"title": "Senior Kubernetes Architect", "dates": "2019-Present", "bullets": []}]}, "Senior Kubernetes"),
    ({"summary": "Computer Science student with Kubernetes."}, "Kubernetes"),
])
def test_wrong_facts_are_reported(change: dict[str, Any], expected: str) -> None:
    assert any(expected.lower() in problem.lower() for problem in checked(**change).wrong)


@pytest.mark.parametrize("bullet", [
    line("Built a packet analyzer in Python.", "Designed a large cloud platform for customers"),  # made-up quote
    line("Raised test coverage to 97%.", "Built a packet analyzer in Python with Scapy"),  # made-up number
    line("Built a packet analyzer in Python and Docker.", "Built a packet analyzer in Python with Scapy"),  # made-up skill
    line("Built a packet analyzer.", "a packet"),  # too short to prove anything
])
def test_unsupported_bullets_are_left_out(bullet: dict[str, str]) -> None:
    good = line("Built a packet analyzer in Python with Scapy.")
    result = checked(projects=[{"title": "Packet analyzer", "details": "Python", "bullets": [good, bullet]}])
    assert [b.text for b in result.draft.projects[0].bullets] == [good["text"]]
    assert len(result.removed) == 1


def test_unknown_skills_and_empty_projects_are_left_out() -> None:
    result = checked(
        skills=[{"category": "Tools", "items": ["Git", "Perl"]}, {"category": "Cloud", "items": ["AWS"]}],
        projects=[{"title": "Packet analyzer", "details": "", "bullets": [line("Invented.", "never written anywhere")]}])
    assert [(g.category, g.items) for g in result.draft.skills] == [("Tools", ["Git"])]
    assert result.draft.projects == [] and len(result.removed) == 4


@pytest.mark.parametrize("text", ["", "not json", "[]", "{}"])
def test_unreadable_reply(text: str) -> None:
    with pytest.raises(DraftError):
        parse(text)


def test_dashes_and_schema_and_prompt() -> None:
    assert parse(reply(payload(headline="QA \u2014 Student")).text).headline == "QA - Student"
    assert "$ref" not in str(SCHEMA) and "title" in SCHEMA["properties"]["projects"]["items"]["properties"]
    prompt = build_prompt("QA", "Acme", "the job", SOURCES)
    assert prompt.count('newest="true"') == 1 and prompt.index("February 2027") < prompt.index("December 2026")


# --- Layout ---------------------------------------------------------------------------


def text_of(docx: bytes) -> str:
    return "\n".join(p.text for p in Document(io.BytesIO(docx)).paragraphs)


def render(pages: list[int], draft: Any, make: Any = lambda docx: b"pdf") -> Rendered:
    return render_one_page(draft, make, lambda _pdf: pages.pop(0))


def test_one_page_is_left_alone() -> None:
    result = render([1], checked().draft)
    assert result.pages == 1 and result.trimmed == [] and "Volunteer Experience" in text_of(result.docx)


def test_trimming_order_keeps_every_date() -> None:
    draft = checked(interests=[line("Git", "Skills: Python, C, Scapy, Git, Linux")]).draft
    result = render([2] * 5, draft)
    assert result.trimmed[0] == "Interests" and len(result.trimmed) == 3
    assert {t.split(":")[0] for t in result.trimmed[1:]} == {"Volunteer Experience", "Military Service"}
    text = text_of(result.docx)
    assert result.pages == 2 and "Git" in str(draft.interests)  # the draft itself is untouched
    for dates in ("2022-Present", "2019-Present", "2014-2017", "2012-2014"):
        assert dates in text
    assert "Wrote automated tests" in text


def test_docx_reads_well_for_ats() -> None:
    document = Document(io.BytesIO(build_docx(checked().draft, ROOMY)))
    assert not document.tables
    assert "\uf0b7" not in document.part.numbering_part.element.xml
    assert [p.text for p in document.paragraphs if p.style.name == "Heading 1"] == [
        "Summary", "Projects", "Skills", "Education", "Work Experience", "Military Service", "Volunteer Experience",
        "Languages"]


def test_without_libreoffice_the_docx_is_kept() -> None:
    def broken(_docx: bytes) -> bytes:
        raise RenderError("LibreOffice is not installed.")

    result = render([], checked().draft, broken)
    assert result.pdf is None and result.pages is None and result.docx


# --- The whole run --------------------------------------------------------------------


@pytest.mark.parametrize(("company", "title", "expected"), [
    ("NVIDIA", "QA Engineer", "Niv Turk CV NVIDIA QA Engineer"),
    ("NVIDIA", "", "Niv Turk CV NVIDIA"),
    ("A/B: Co.", 'C++ <Dev> "x"?', "Niv Turk CV A B Co. C++ Dev x"),
    ("חברה", "מפתח", "Niv Turk CV חברה מפתח"),
])
def test_file_name(company: str, title: str, expected: str) -> None:
    assert file_name("NIV TURK", company, title) == expected


def add_cv(session: Session, data_dir: Path, name: str, text: str, modified: str, generated: bool = False) -> CvFile:
    cv, _ = store_cv(session, data_dir, name, make_docx([*text.splitlines(), modified]), 10**7)
    cv.modified, cv.generated = modified, generated
    session.commit()
    return cv


def test_sources_newest_first_without_copies_generated_or_other_people(session: Session, data_dir: Path) -> None:
    relevant = add_cv(session, data_dir, "Niv Turk CV b.docx", OLD + "\nKubernetes Docker Terraform clusters", "2026-01-01")
    add_cv(session, data_dir, "Niv Turk CV c.docx", "\n".join(f"word{i} other{i}" for i in range(60)), "2026-02-01")
    newest = add_cv(session, data_dir, "Niv_Turk_CV_a.docx", NEW, "2026-12-27")
    add_cv(session, data_dir, "Niv Turk CV copy.docx", NEW, "2026-12-01")
    add_cv(session, data_dir, "Niv Turk CV made.docx", "made by the app " * 9, "2026-12-30", generated=True)
    add_cv(session, data_dir, "CV - Someone Else.docx", "somebody with Kubernetes and a very different life " * 5, "2026-12-29")
    picked = pick_sources(session, "Kubernetes and Docker", "Niv Turk")
    assert picked[:2] == [newest, relevant] and len(picked) == 3


@pytest.fixture
def application(session: Session) -> Application:
    row = create_application(session, ApplicationInput(
        company="Acme", title="QA Engineer", jd_text=read_fixture("jd_english.txt")))
    session.commit()
    return row


class Saver:
    def __init__(self, error: str = "") -> None:
        self.error, self.saved = error, []  # type: ignore[var-annotated]

    def save(self, name: str, files: list[tuple[str, str, bytes]]) -> str:
        if self.error:
            raise SaveError(self.error)
        self.saved.append((name, [extension for extension, _, _ in files]))
        return "https://drive.example/file"


def generate(session: Session, data_dir: Path, application: Application, fake: FakeAiClient,
             saver: Saver | None = None) -> GeneratedCv:
    from app.services.settings import set_setting

    set_setting(session, "ai", {"auto_score": False})
    session.commit()
    pdf = make_pdf(["Niv Example created CV"])
    generator = CvGenerator(make_session_factory(session.get_bind()), fake, Config(_env_file=None, data_dir=data_dir), lambda: saver,
                            lambda draft: render_one_page(draft, lambda _docx: pdf))
    row = generator.start(session, application)
    assert row is not None and generator.start(session, application) is None  # one at a time
    row_id = row.id
    generator.run(row_id)
    session.expire_all()
    return session.get(GeneratedCv, row_id)  # type: ignore[return-value]


@pytest.fixture
def cvs(session: Session, data_dir: Path) -> None:
    add_cv(session, data_dir, "Niv Turk CV old.docx", OLD, "2026-10-21")
    add_cv(session, data_dir, "Niv Turk CV new.docx", NEW, "2026-12-27")


def test_run_stores_attaches_and_saves(session, data_dir, application, cvs) -> None:  # type: ignore[no-untyped-def]
    fake, saver = FakeAiClient(reply(payload())), Saver()
    row = generate(session, data_dir, application, fake, saver)
    assert (row.status, row.error, row.report["pages"], row.report["gaps"]) == ("ok", None, 1, ["Perl"])
    assert saver.saved == [("Niv Example CV Acme QA Engineer", ["docx", "pdf"])]
    assert row.drive_url and session.get(CvFile, row.cv_file_id).original_name.endswith(".pdf")
    assert all(session.get(CvFile, i).generated for i in (row.cv_file_id, row.docx_file_id))
    assert [v.cv_file_id for v in application.cv_versions] == [row.cv_file_id]


def test_mistakes_are_sent_back_once(session, data_dir, application, cvs) -> None:  # type: ignore[no-untyped-def]
    fake = FakeAiClient(reply(payload(summary="Graduating December 2026.")), reply(payload()))
    assert generate(session, data_dir, application, fake).status == "ok"
    assert "december 2026" in fake.calls[1]["messages"][-1]["content"]


def test_a_wrong_fact_twice_makes_no_cv(session, data_dir, application, cvs) -> None:  # type: ignore[no-untyped-def]
    bad = payload(summary="Graduating December 2026.")
    row = generate(session, data_dir, application, FakeAiClient(reply(bad), reply(bad)))
    assert row.status == "failed" and "newest CV" in row.error
    assert not session.scalars(select(CvFile).where(CvFile.generated.is_(True))).all()


def test_unsupported_twice_is_left_out_and_reported(session, data_dir, application, cvs) -> None:  # type: ignore[no-untyped-def]
    bad = payload(skills=[{"category": "Languages", "items": ["Python", "Perl"]}])
    row = generate(session, data_dir, application, FakeAiClient(reply(bad), reply(bad)))
    assert row.status == "ok" and "Perl" in row.report["removed"][0]


def test_failures_are_explained(session, data_dir, application) -> None:  # type: ignore[no-untyped-def]
    assert "no CV" in generate(session, data_dir, application, FakeAiClient()).error
    add_cv(session, data_dir, "Niv Turk CV.docx", NEW, "2026-12-27")
    assert "connect" in generate(session, data_dir, application, FakeAiClient(api_down())).error
    application.jd_text = "short"
    session.commit()
    assert "job description" in generate(session, data_dir, application, FakeAiClient()).error


def test_drive_failure_keeps_the_cv(session, data_dir, application, cvs) -> None:  # type: ignore[no-untyped-def]
    row = generate(session, data_dir, application, FakeAiClient(reply(payload())), Saver("no connection"))
    assert row.status == "ok" and row.drive_error == "no connection" and row.cv_file_id


def test_restart_ends_a_run_that_was_cut_off(session, application) -> None:  # type: ignore[no-untyped-def]
    session.add(GeneratedCv(application_id=application.id, status="running", report={}))
    session.commit()
    fail_interrupted(session)
    assert latest_generated(session, application.id).status == "failed"


# --- The page -------------------------------------------------------------------------


@pytest.fixture
def web(tmp_path: Path) -> Iterator[TestClient]:
    config = Config(_env_file=None, data_dir=tmp_path / "appdata", allowed_hosts="testserver")
    fake = FakeAiClient()
    with TestClient(create_app(config, ai_client=fake)) as client:
        client.fake = fake  # type: ignore[attr-defined]
        yield client


def test_page_shows_the_result(web: TestClient) -> None:
    web.fake.queue(api_down(), api_down())  # type: ignore[attr-defined]  # scoring the uploaded CV
    url = add_application(web)
    assert "Create a CV for this job" in web.get(url).text
    web.fake.replies = [reply("not json"), reply("not json")]  # type: ignore[attr-defined]
    page = web.post(f"{url}/generate-cv").text
    assert "not a valid CV" in page and "Create a CV for this job" not in page.split("Create again")[0].split("generated-cv")[1]
    assert web.get(f"{url}/generated", headers={"HX-Request": "true"}).headers["HX-Refresh"] == "true"


def test_page_with_a_created_cv(web: TestClient) -> None:
    web.fake.queue(api_down(), api_down())  # type: ignore[attr-defined]
    url = add_application(web)
    with web.app.state.session_factory() as session:  # type: ignore[attr-defined]
        store_cv(session, web.app.state.config.resolved_data_dir, "Niv Turk CV.docx",  # type: ignore[attr-defined]
                 make_docx(NEW.splitlines()), 10**7)[0].modified = "2099-01-01"
        session.commit()
    pdf = make_pdf(["Niv Example created CV"])
    web.app.state.cv_generator._render = lambda draft: render_one_page(draft, lambda _docx: pdf)  # type: ignore[attr-defined]
    bad = payload(skills=[{"category": "Languages", "items": ["Python", "Perl"]}])
    web.fake.replies = [reply(bad), reply(bad), api_down()]  # type: ignore[attr-defined]
    page = web.post(f"{url}/generate-cv").text
    panel = page.split('id="generated-cv"')[1].split("</section>")[0]
    assert "PDF" in panel and "Left out, no CV supports it" in panel and "QA role" in panel
    link = panel.split('href="')[1].split('"')[0]
    assert web.get(link).content == pdf


def test_no_claude_no_button(client: TestClient) -> None:
    url = add_application(client)
    assert "Connect Claude to create" in client.get(url).text
    assert client.post(f"{url}/generate-cv").status_code == 200
