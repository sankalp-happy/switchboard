"""Settings: ranges, and names in .env that nothing reads."""

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from core.config import COMPOSE_SETTINGS, Settings, unknown_settings

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("name, value", [
    ("CACHE_TTL_SECONDS", "-1"),
    ("CACHE_SIMILARITY_THRESHOLD", "1.1"),
    ("CACHE_SIMILARITY_THRESHOLD", "nan"),
    ("BREAKER_FAILURES", "0"),
    ("BREAKER_COOLDOWN_SECONDS", "-1"),
    ("BREAKER_COOLDOWN_SECONDS", "inf"),
    ("REQUEST_LOG_RETENTION_DAYS", "30"),
    ("LOG_FORMAT", "xml"),
    ("PORT", "sk-pasted-on-the-wrong-line"),
])
def test_bad_values_are_refused_by_name_only(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)
    assert name in str(error.value)
    assert "input_value" not in str(error.value)


def test_misspelled_settings_are_reported_without_their_value(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(
        "CACHE_TTL_SECOND=secret-value\nQWERTY=secret-value\n"
        "REDIS_PASSWORD=x\nGATEWAY_PORT=8001\nCOMPOSE_PROJECT_NAME=x\nCACHE_TTL_SECONDS=5\n"
    )
    monkeypatch.setattr("core.config.settings", Settings(_env_file=env))
    misspelled, unrelated = unknown_settings()
    assert "CACHE_TTL_SECOND " in misspelled and "Did you mean CACHE_TTL_SECONDS?" in misspelled
    assert "QWERTY" in unrelated and "Did you mean" not in unrelated
    assert "secret-value" not in misspelled + unrelated


def test_env_example_lists_exactly_the_known_settings():
    """setup.sh takes the known names from .env.example, the gateway from the code."""
    listed = re.findall(r"^([A-Z_]+)=", (ROOT / ".env.example").read_text(), re.M)
    assert sorted(listed) == sorted({*Settings.model_fields, *COMPOSE_SETTINGS})
