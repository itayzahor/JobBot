"""Render a resume (JSON data) to a one-page PDF and verify it.

Content and layout are kept apart: the resume is plain data (see `example_resume.json` for the
shape), `template.html` is the design - a copy of the Google Slides resume. Rendering goes through
headless Chromium (Playwright), which writes the PDF directly - no print dialog - so links stay
real, clickable link annotations (the Slides print path had lost the LinkedIn link).

Every render is checked, and a failed check raises instead of handing back a broken resume:
- fit:   the main column ends above the bottom of the page, and the sidebar's skills end above the
  Military Service line (the line over Languages may not be lower than it - user, 2026-12-07:
  a longer sidebar looks crowded);
- links: every URL in the data is a clickable link in the PDF;
- fonts: Poppins actually loaded (a silent fallback font would change the layout);
- About Me: at most MAX_ABOUT_LINES lines - a longer one pushes everything below it down, and line
  count (not word count) is what decides that, since it depends on the font and column width.
"""

import base64
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import sync_playwright
from pypdf import PdfReader

HERE = Path(__file__).resolve().parent
FONTS_DIR = HERE / "fonts"
PX_PER_MM = 96 / 25.4  # CSS pixels per millimetre
MAX_ABOUT_LINES = 4
LINE_TOLERANCE_MM = 0.3  # the two lines may meet; sub-pixel rounding isn't an overflow
# Rendered line count of the About Me paragraph: its height over its line height.
_ABOUT_LINES_JS = """() => {
    const el = document.getElementById('about');
    return Math.round(el.getBoundingClientRect().height / parseFloat(getComputedStyle(el).lineHeight));
}"""


class ResumeCheckError(Exception):
    """The rendered resume failed a check (overflow, missing link, font)."""


@dataclass
class RenderResult:
    html_path: Path | None  # only when the caller asked to keep the HTML (render_resume.py)
    pdf_path: Path
    main_free_mm: float     # empty space left at the bottom of the main column
    sidebar_free_mm: float  # from the line over Languages down to the Military Service line
    about_lines: int        # rendered lines of the About Me paragraph
    links: list[str]        # link URLs found in the PDF


def _font_b64(name: str) -> str:
    return base64.b64encode((FONTS_DIR / name).read_bytes()).decode("ascii")


def build_html(resume: dict) -> str:
    """Fill the template with the resume data (autoescaped)."""
    env = Environment(loader=FileSystemLoader(HERE), autoescape=select_autoescape(["html"]))
    fonts = {"regular": _font_b64("Poppins-Regular.ttf"), "bold": _font_b64("Poppins-Bold.ttf")}
    return env.get_template("template.html").render(r=resume, fonts=fonts)


def expected_urls(resume: dict) -> set[str]:
    """Every URL the resume links to - each one must come out clickable in the PDF."""
    urls = {f"mailto:{resume['contact']['email']}"}
    urls |= {link["url"] for link in resume["contact"]["links"]}
    urls |= {p["link"]["url"] for p in resume["projects"] if p.get("link")}
    return urls


def pdf_links(pdf_path: Path) -> tuple[int, list[str]]:
    """(page count, link URLs) read back from the PDF file itself."""
    reader = PdfReader(str(pdf_path))
    urls = []
    for page in reader.pages:
        for annot in page.get("/Annots") or []:
            a = annot.get_object()
            if a.get("/Subtype") == "/Link" and "/A" in a and "/URI" in a["/A"]:
                urls.append(str(a["/A"]["/URI"]))
    return len(reader.pages), urls


def render(resume: dict, out_pdf: Path, keep_html: Path | None = None) -> RenderResult:
    """Render `resume` to `out_pdf` and run every check. The HTML it renders from (~420 KB - the
    font is embedded) is a temporary file unless `keep_html` names where to keep it: nothing in
    the app uses it after the PDF exists, and a copy per resume was 95% of the disk they used."""
    out_pdf = Path(out_pdf).resolve()
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = None
    if keep_html:
        html_path = Path(keep_html).resolve()
    else:
        tmp_dir = tempfile.TemporaryDirectory()
        html_path = Path(tmp_dir.name) / "resume.html"
    html_path.write_text(build_html(resume), encoding="utf-8")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(html_path.as_uri())
        page.evaluate("document.fonts.ready")
        fonts_ok = page.evaluate("document.fonts.check('11pt Poppins') && document.fonts.check('bold 13pt Poppins')")
        # Main: how far its content ends from the page bottom. Sidebar: how far the line over
        # Languages is above the Military Service line.
        free = page.evaluate("""() => {
            const pageBottom = document.querySelector('.page').getBoundingClientRect().bottom;
            const lastBottom = (col) => {
                const kids = [...document.getElementById(col).children];
                return Math.max(...kids.map(k => k.getBoundingClientRect().bottom));
            };
            const top = (id) => document.getElementById(id).getBoundingClientRect().top;
            return {main: pageBottom - lastBottom('main'), sidebar: top('military') - top('languages')};
        }""")
        about_lines = page.evaluate(_ABOUT_LINES_JS)
        page.pdf(path=str(out_pdf), width="210mm", height="300mm", print_background=True)
        browser.close()
    if tmp_dir:
        tmp_dir.cleanup()
        html_path = None

    pages, links = pdf_links(out_pdf)
    sidebar_free = free["sidebar"] / PX_PER_MM
    if -LINE_TOLERANCE_MM <= sidebar_free < 0:
        sidebar_free = 0.0
    result = RenderResult(html_path, out_pdf, free["main"] / PX_PER_MM, sidebar_free,
                          about_lines, links)

    problems = []
    if not fonts_ok:
        problems.append("Poppins font did not load")
    if about_lines > MAX_ABOUT_LINES:
        problems.append(f"About Me is {about_lines} lines - max {MAX_ABOUT_LINES}")
    if pages != 1:
        problems.append(f"PDF has {pages} pages, expected 1")
    if result.main_free_mm < 0:
        problems.append(f"main column overflows the page by {-result.main_free_mm:.1f} mm")
    if result.sidebar_free_mm < 0:
        problems.append(f"sidebar goes {-result.sidebar_free_mm:.1f} mm past the Military Service line")
    missing = expected_urls(resume) - set(links)
    if missing:
        problems.append(f"links missing from the PDF: {sorted(missing)}")
    if problems:
        raise ResumeCheckError("; ".join(problems))
    return result


def about_line_counts(resume: dict, abouts: list[str]) -> list[int]:
    """How many lines each About Me text would take on this resume (one browser for all)."""
    counts = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        for text in abouts:
            page.set_content(build_html({**resume, "about": text}))
            page.evaluate("document.fonts.ready")
            counts.append(page.evaluate(_ABOUT_LINES_JS))
        browser.close()
    return counts


def load(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))
