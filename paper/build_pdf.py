"""Render paper/forge.html to paper/forge.pdf with headless Chromium (Playwright).

    py -3.13 paper/make_figures.py && py -3.13 paper/build_pdf.py
"""
import pathlib
import sys

from playwright.sync_api import sync_playwright

here = pathlib.Path(__file__).resolve().parent
src = here / "forge.html"
out = here / "forge.pdf"
html = src.read_text(encoding="utf-8")
if "{{" in html and "--draft" not in sys.argv:
    sys.exit("unfilled placeholders in forge.html; pass --draft to render anyway")
with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page()
    page.goto(src.as_uri())
    page.wait_for_load_state("networkidle")
    page.pdf(path=str(out), format="A4", print_background=True, display_header_footer=True,
             header_template="<span></span>",
             footer_template='<div style="font-size:8px;width:100%;text-align:center;color:#666">'
                             '<span class="pageNumber"></span></div>',
             margin={"top": "18mm", "bottom": "18mm", "left": "16mm", "right": "16mm"})
    browser.close()
print("wrote", out)
