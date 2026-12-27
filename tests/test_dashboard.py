"""The dashboard has no build step, so these are the two mistakes nothing else would catch."""

import re
from pathlib import Path

VIS = Path(__file__).resolve().parent.parent / "vis"


def test_untrusted_text_never_becomes_html():
    # Callers choose model and client names, and an admin token sits in localStorage.
    script = (VIS / "app.js").read_text()
    assert not re.search(r"\.(innerHTML|outerHTML|insertAdjacentHTML)\b|document\.write", script)
    assert "'unsafe-inline'" not in (VIS / "index.html").read_text()


def test_the_image_contains_every_file_the_page_loads():
    page = (VIS / "index.html").read_text()
    files = re.findall(r'(?:src|href)="([\w.-]+\.(?:js|css))"', page)
    copied = re.search(r"^COPY (.*index\.html.*)$", (VIS / "Dockerfile").read_text(), re.M).group(1).split()
    assert files and set(files) <= set(copied)
