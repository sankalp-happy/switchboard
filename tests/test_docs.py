"""Fails when the docs and the code disagree on anything that can be listed."""

import re
from pathlib import Path

import pytest

from core import metrics
from core.config import Settings
from gateway.main import app

ROOT = Path(__file__).parent.parent
PAGES = [
    "README.md", "CONTRIBUTING.md", "SECURITY.md", "scripts/README.md",
    *(f"docs/{p.name}" for p in (ROOT / "docs").glob("*.md")),
]
README, SITE = "README.md", "site/docs.html"
ENV_VARS = set(re.findall(r"^([A-Z_]+)=", (ROOT / ".env.example").read_text(), re.M))


def read(page: str) -> str:
    return (ROOT / page).read_text()


def table_rows(page: str) -> list[str]:
    """Table rows with the HTML tags and backticks removed."""
    rows = re.findall(r"<tr>.*?</tr>|^\|[^\n]*", read(page), re.M | re.S)
    return [re.sub(r"<[^>]+>|[`|]", " ", row) for row in rows]


@pytest.mark.parametrize("page", [README, SITE, "docs/api-reference.md"])
def test_admin_routes(page):
    actual = {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items() if path.startswith("/admin")
        for method in methods
    }
    route = re.compile(r"^\s*(GET|POST|PATCH|PUT|DELETE)\s+(/admin\S*)")
    assert {m.groups() for row in table_rows(page) if (m := route.match(row))} == actual


@pytest.mark.parametrize("page", [README, SITE, "docs/configuration.md"])
def test_settings(page):
    first_cells = {row.split()[0] for row in table_rows(page) if row.split()}
    assert ENV_VARS - first_cells == set(), "missing from the page"
    # API_URL belongs to the dashboard image and DEFAULT_MAX_TOKENS is a constant in the code.
    stale = {c for c in first_cells if re.fullmatch(r"[A-Z_]+_(PORT|TOKENS|PASSWORD|KEY|URL)", c)}
    assert stale - ENV_VARS - {"API_URL", "DEFAULT_MAX_TOKENS"} == set(), "no such setting"


def test_env_example_has_every_setting():
    assert set(Settings.model_fields) - ENV_VARS == set()


@pytest.mark.parametrize("page", [README, SITE, "docs/observability.md"])
def test_metrics(page):
    names = {
        m._name + ("_total" if m._type == "counter" else "")
        for m in vars(metrics).values() if hasattr(m, "_name")
    }
    first_cells = {row.split()[0] for row in table_rows(page) if row.split()}
    assert {c for c in first_cells if c.startswith("switchboard_")} == names


@pytest.mark.parametrize("page", [README, SITE, "docs/development.md"])
def test_test_files(page):
    actual = {p.name for p in (ROOT / "tests").glob("test_*.py")}
    listed = {Path(row.split()[0]).name for row in table_rows(page) if row.split()}
    assert {name for name in listed if name.startswith("test_")} == actual


@pytest.mark.parametrize("page", PAGES)
def test_links_and_citations(page):
    text = read(page)
    links = re.findall(r"\]\((?!https?:|#)([^)#\s]+)", text)
    assert [link for link in links if not (ROOT / page).parent.joinpath(link).exists()] == []
    assert re.findall(r"`[\w/.-]+\.(?:py|yml):\d+", text) == [], "cite the symbol, not the line"
