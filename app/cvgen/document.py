"""Turns a checked draft into a one-page DOCX and PDF.

One column, standard headings, no tables, text boxes, headers or icons, so ATS parsers read it
in order. LibreOffice makes the PDF, and the page count is taken from that PDF.
"""

import io
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from app.cvgen.content import Draft, Entry

FONT = "Calibri"  # LibreOffice on the server uses Carlito, which has the same letter widths
PAGE = (Pt(595.3), Pt(841.9))  # A4
RENDER_TIMEOUT = 90


class RenderError(Exception):
    pass


@dataclass
class Rendered:
    docx: bytes
    pdf: bytes | None
    pages: int | None  # None: no LibreOffice, so not measured
    trimmed: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Look:
    size: float
    margin: float  # points
    gap: float


ROOMY, TIGHT = Look(10.5, 45, 5), Look(10, 36, 3)


def build_docx(draft: Draft, look: Look) -> bytes:
    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = PAGE
    section.left_margin = section.right_margin = Pt(look.margin + 6)
    section.top_margin = section.bottom_margin = Pt(look.margin - 6)
    width = section.page_width - section.left_margin - section.right_margin
    normal = document.styles["Normal"]
    normal.font.name, normal.font.size = FONT, Pt(look.size)
    normal.element.rPr.rFonts.set(qn("w:cs"), FONT)
    normal.paragraph_format.space_after = normal.paragraph_format.space_before = Pt(0)
    normal.paragraph_format.line_spacing = 1.0
    _plain_bullets(document)
    document.core_properties.author, document.core_properties.title = draft.name, f"{draft.name} CV"

    def paragraph(text: str = "", bold: bool = False, size: float | None = None, center: bool = False,
                  before: float = 0):  # type: ignore[no-untyped-def]
        p = document.add_paragraph()
        p.paragraph_format.space_before = Pt(before)
        if center:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        if text:
            run = p.add_run(text)
            run.bold = bold
            if size:
                run.font.size = Pt(size)
        return p

    def heading(text: str) -> None:
        p = document.add_paragraph(style="Heading 1")
        p.paragraph_format.space_before, p.paragraph_format.space_after = Pt(look.gap + 1), Pt(1)
        run = p.add_run(text)
        run.font.name, run.font.size, run.bold = FONT, Pt(look.size + 1.5), True
        run.font.color.rgb = RGBColor(0x1F, 0x3A, 0x5F)
        run._element.rPr.rFonts.set(qn("w:ascii"), FONT)
        borders, bottom = OxmlElement("w:pBdr"), OxmlElement("w:bottom")
        for name, value in (("val", "single"), ("sz", "4"), ("space", "1"), ("color", "8A9BB0")):
            bottom.set(qn(f"w:{name}"), value)
        borders.append(bottom)
        p._p.get_or_add_pPr().insert_element_before(borders, "w:shd", "w:tabs", "w:spacing", "w:ind", "w:jc")

    def titled(title: str, right: str) -> None:
        p = paragraph(title, bold=True, before=look.gap / 2)
        if right:
            p.paragraph_format.tab_stops.add_tab_stop(width, WD_TAB_ALIGNMENT.RIGHT)
            p.add_run(f"\t{right}")

    def bullet(text: str) -> None:
        p = document.add_paragraph(text, style="List Bullet")
        p.paragraph_format.left_indent, p.paragraph_format.first_line_indent = Pt(14), Pt(-10)

    def entries(name: str, items: list[Entry]) -> None:
        if items:
            heading(name)
        for entry in items:
            titled(entry.title, entry.dates)
            for line in entry.bullets:
                bullet(line.text)

    paragraph(draft.name.upper(), bold=True, size=look.size + 7, center=True)
    paragraph(draft.headline, size=look.size + 1, center=True)
    paragraph(draft.contact, size=look.size - 0.5, center=True)
    heading("Summary")
    paragraph(draft.summary)
    if draft.projects:
        heading("Projects")
    for project in draft.projects:
        p = paragraph(project.title, bold=True, before=look.gap / 2)
        if project.details:
            p.add_run(f" | {project.details}")
        for line in project.bullets:
            bullet(line.text)
    heading("Skills")
    for group in draft.skills:
        paragraph(f"{group.category}: ", bold=True).add_run(", ".join(group.items))
    heading("Education")
    for education in draft.education:
        titled(education.title, education.dates)
        for text in education.lines:
            paragraph(text)
    if draft.courses:
        heading("Relevant Courses")
    for course in draft.courses:
        paragraph(f"{course.name}: ", bold=True).add_run(course.description)
    entries("Work Experience", draft.experience)
    entries("Military Service", draft.military)
    entries("Volunteer Experience", draft.volunteer)
    if draft.languages:
        heading("Languages")
        paragraph(draft.languages)
    if draft.interests:
        heading("Interests")
    for line in draft.interests:
        paragraph(line.text)

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _plain_bullets(document) -> None:  # type: ignore[no-untyped-def]
    """Word's default bullet is a private character of the Symbol font, which parsers read as garbage."""
    for level in document.part.numbering_part.element.iter(qn("w:lvl")):
        text, fonts = level.find(qn("w:lvlText")), level.find(f"{qn('w:rPr')}/{qn('w:rFonts')}")
        if text is not None and text.get(qn("w:val")) == "\uf0b7":
            text.set(qn("w:val"), "\u2022")
            if fonts is not None:
                for name in ("ascii", "hAnsi", "cs"):
                    fonts.set(qn(f"w:{name}"), FONT)


def find_office() -> str | None:
    return shutil.which("soffice") or shutil.which("libreoffice")


def to_pdf(docx: bytes) -> bytes:
    office = find_office()
    if office is None:
        raise RenderError("LibreOffice is not installed.")
    with tempfile.TemporaryDirectory(prefix="job-tracker-cv-", ignore_cleanup_errors=True) as folder:
        source = Path(folder) / "cv.docx"
        source.write_bytes(docx)
        try:
            subprocess.run(
                [office, f"-env:UserInstallation={(Path(folder) / 'profile').as_uri()}", "--headless",
                 "--convert-to", "pdf", "--outdir", folder, str(source)],
                capture_output=True, timeout=RENDER_TIMEOUT, check=True,
            )
            return source.with_suffix(".pdf").read_bytes()
        except (subprocess.SubprocessError, OSError) as exc:
            raise RenderError(f"The PDF could not be made ({type(exc).__name__}).") from exc


def count_pages(pdf: bytes) -> int:
    with pdfplumber.open(io.BytesIO(pdf)) as document:
        return len(document.pages)


def render_one_page(draft: Draft, make_pdf: Callable[[bytes], bytes] = to_pdf,
                    pages_of: Callable[[bytes], int] = count_pages) -> Rendered:
    """Render, and shorten until it fits one page.

    Order: tighter layout, then Interests, then bullets of Military Service and Volunteer
    Experience. Nothing else is cut: past that the CV stays on two pages and Niv decides.
    """
    draft = draft.model_copy(deep=True)
    trimmed: list[str] = []
    look = ROOMY
    while True:
        docx = build_docx(draft, look)
        try:
            pdf = make_pdf(docx)
        except RenderError:
            return Rendered(docx, None, None, trimmed)
        pages = pages_of(pdf)
        if pages <= 1:
            return Rendered(docx, pdf, pages, trimmed)
        if look is ROOMY:
            look = TIGHT
        elif draft.interests:
            draft.interests = []
            trimmed.append("Interests")
        elif cut := _cut_bullet(draft):
            trimmed.append(cut)
        else:
            return Rendered(docx, pdf, pages, trimmed)


def _cut_bullet(draft: Draft) -> str | None:
    """Drop the last (least relevant) bullet of the longer of the two sections."""
    candidates = [(name, entry) for name, items in (("Volunteer Experience", draft.volunteer),
                                                    ("Military Service", draft.military))
                  for entry in items if entry.bullets]
    if not candidates:
        return None
    name, entry = max(candidates, key=lambda pair: len(pair[1].bullets))
    return f"{name}: {entry.bullets.pop().text}"
