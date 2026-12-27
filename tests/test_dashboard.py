"""The dashboard has no build step, so these are the mistakes nothing else would catch."""

import re
from pathlib import Path

from gateway.admin import AddProviderRequest
from gateway.admin_analytics import PriceBody
from routing.router import BUILT_IN_PROVIDERS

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


def test_saving_a_price_sends_every_field():
    # PUT /admin/prices resets a field that is left out.
    script = (VIS / "app.js").read_text()
    call = re.search(r"api\('PUT', '/admin/prices', \{(.*?)\}\)", script, re.S).group(1)
    assert set(PriceBody.model_fields) <= set(re.findall(r"\w+", call))


def test_the_ready_made_providers_are_stored_as_shown():
    script = (VIS / "app.js").read_text()
    presets = re.findall(r"(\w+): '(.*)'", re.search(r"const PRESETS = \{(.*?)\n\}", script, re.S).group(1))
    assert presets
    for name, url in presets:
        body = AddProviderRequest(name=name, base_url=url)
        assert (body.name, body.base_url) == (name, url)
        assert name not in BUILT_IN_PROVIDERS
