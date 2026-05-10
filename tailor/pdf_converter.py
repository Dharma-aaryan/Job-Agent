"""Convert tailored markdown documents to clean one-page PDFs.

Uses Playwright (already installed for browser automation) to render
Markdown -> HTML -> PDF. No extra system dependencies beyond `markdown` lib.
"""

from __future__ import annotations
import logging
from pathlib import Path
from playwright.sync_api import sync_playwright
import markdown as md_lib

log = logging.getLogger(__name__)


RESUME_CSS = """
@page { size: Letter; margin: 0.5in; }
* { box-sizing: border-box; }
body {
    font-family: 'Helvetica', 'Arial', sans-serif;
    font-size: 10pt;
    line-height: 1.35;
    color: #1a1a1a;
    margin: 0;
}
h1 {
    font-size: 18pt;
    margin: 0 0 2pt 0;
    text-align: center;
    letter-spacing: 0.5pt;
}
h1 + p {
    text-align: center;
    font-size: 9pt;
    margin: 0 0 10pt 0;
    color: #444;
}
h2 {
    font-size: 11pt;
    text-transform: uppercase;
    letter-spacing: 0.6pt;
    border-bottom: 1pt solid #444;
    margin: 9pt 0 3pt 0;
    padding-bottom: 1pt;
}
h3 { font-size: 10.5pt; margin: 4pt 0 1pt 0; }
p { margin: 2pt 0; }
ul { margin: 1pt 0 4pt 0; padding-left: 16pt; }
li { margin: 1pt 0; }
strong { font-weight: 600; }
em { font-style: italic; }
hr { display: none; }
a { color: inherit; text-decoration: none; }
"""

COVER_CSS = """
@page { size: Letter; margin: 0.85in; }
* { box-sizing: border-box; }
body {
    font-family: 'Helvetica', 'Arial', sans-serif;
    font-size: 11pt;
    line-height: 1.5;
    color: #1a1a1a;
    margin: 0;
}
p { margin: 0 0 10pt 0; }
"""


def _strip_tailoring_notes(md_text: str) -> str:
    """Remove the TAILORING_NOTES trailer from the rendered PDF."""
    lines = md_text.splitlines()
    out: list[str] = []
    skip_rest = False
    for line in lines:
        if line.startswith("TAILORING_NOTES:"):
            skip_rest = True
        if skip_rest:
            continue
        out.append(line)
    while out and out[-1].strip() in ("", "---"):
        out.pop()
    return "\n".join(out)


def md_to_pdf(md_path: Path, kind: str = "resume") -> Path:
    """Convert a markdown file to a PDF written next to it. Returns the PDF path."""
    md_path = Path(md_path)
    md_text = _strip_tailoring_notes(md_path.read_text())
    html_body = md_lib.markdown(md_text, extensions=["fenced_code", "sane_lists"])
    css = RESUME_CSS if kind == "resume" else COVER_CSS
    html = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<style>{css}</style></head><body>{html_body}</body></html>"
    )

    pdf_path = md_path.with_suffix(".pdf")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        # Viewport matches Letter at 96 dpi (8.5 × 11 in)
        page.set_viewport_size({"width": 816, "height": 1056})
        page.set_content(html, wait_until="domcontentloaded")

        if kind == "resume":
            # Auto-shrink content to fit exactly one page.
            # Letter = 11 in, 0.5 in margins top+bottom → 10 in content = 960 px at 96 dpi.
            shrink_result = page.evaluate("""() => {
                const TARGET_H = 960;
                const body = document.body;
                const actualH = body.scrollHeight;
                if (actualH <= TARGET_H) return {shrunk: false, scale: 1.0};
                const scale = TARGET_H / actualH;
                body.style.transform = `scale(${scale.toFixed(5)})`;
                body.style.transformOrigin = 'top left';
                // Widen the body so content doesn't reflow after scaling down
                body.style.width = `${Math.round(100 / scale)}%`;
                return {shrunk: true, scale};
            }""")
            if shrink_result.get("shrunk"):
                log.info(
                    "Resume auto-scaled to %.1f%% to fit one page (was %d px tall)",
                    shrink_result["scale"] * 100,
                    round(960 / shrink_result["scale"]),
                )

        page.pdf(
            path=str(pdf_path),
            format="Letter",
            print_background=True,
            prefer_css_page_size=True,
        )
        browser.close()
    log.info("Generated PDF: %s", pdf_path)
    return pdf_path
