from difflib import get_close_matches
from typing import Iterable, Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# In .env for docker-compose.yml, not for the gateway.
COMPOSE_SETTINGS = {
    "REDIS_PASSWORD", "GRAFANA_ADMIN_PASSWORD",
    "GATEWAY_PORT", "ADMIN_UI_PORT", "PROMETHEUS_PORT", "GRAFANA_PORT",
}


class Settings(BaseSettings):
    # Provider keys (optional — prefer adding via Admin UI / DB)
    GROQ_API_KEY: str = ""
    GOOGLE_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""

    # Redis
    REDIS_URL: str = "redis://localhost:6379/0"

    # Gateway
    PORT: int = Field(8000, ge=0, le=65535)
    HOST: str = "0.0.0.0"

    # Router
    SWITCHBOARD_PROVIDER: str = "groq"

    # SQLite config store
    SQLITE_DB_PATH: str = "data/switchboard.db"

    # Fernet encryption key for API keys at rest
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    ENCRYPTION_KEY: str = ""

    # Gateway auth. Both are comma-separated so a token can be rotated without
    # a coordinated cutover: add the new one, migrate callers, drop the old.
    # Empty means the gateway refuses to start — see gateway/auth.py.
    # Generate with: python -c "import secrets; print(secrets.token_urlsafe(32))"
    ADMIN_TOKENS: str = ""      # guards /admin/* and the OpenAPI docs routes
    CLIENT_TOKENS: str = ""     # guards /v1/*; admin tokens work here too

    # Response cache
    CACHE_TTL_SECONDS: int = Field(3600, ge=0)
    CACHE_SIMILARITY_THRESHOLD: float = Field(0.9, ge=0, le=1)

    # A provider that fails this many times in a row is skipped for the cooldown,
    # as long as the route has another target.
    BREAKER_FAILURES: int = Field(5, ge=1)
    BREAKER_COOLDOWN_SECONDS: float = Field(30.0, ge=0, allow_inf_nan=False)

    # Request log. Monthly budgets are summed from it, so keep at least 31 days.
    REQUEST_LOG_RETENTION_DAYS: int = Field(90, ge=31)

    LOG_FORMAT: Literal["text", "json"] = "text"

    # Where core/alerts.py posts {"text": ...}. Empty = no alerts.
    ALERT_WEBHOOK_URL: str = Field("", pattern=r"^(https?://[^\s/]\S*)?$")

    # Extras are allowed because .env also configures docker compose; the ones nobody
    # reads are reported by unknown_settings(). Rejected values are not echoed, in case
    # a secret was pasted on the wrong line.
    model_config = SettingsConfigDict(env_file=".env", extra="allow", hide_input_in_errors=True)


settings = Settings()


def unknown_settings(names: Iterable[str] | None = None) -> list[str]:
    """A warning for each name in .env that nothing reads. Never includes the value."""
    known = {*Settings.model_fields, *COMPOSE_SETTINGS}
    warnings = []
    for name in settings.model_extra or {} if names is None else names:
        name = name.upper()  # pydantic-settings lowercases them
        if name in known or name.startswith(("COMPOSE_", "DOCKER_")):
            continue
        close = get_close_matches(name, known, n=1, cutoff=0.7)
        hint = f" Did you mean {close[0]}?" if close else ""
        warnings.append(f"{name} in .env is not a SwitchBoard setting and has no effect.{hint}")
    return warnings
