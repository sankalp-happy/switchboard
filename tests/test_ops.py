"""Startup and shutdown, readiness, JSON logs, the container entrypoint and the mock provider."""

import json
import logging
import os
import subprocess
from pathlib import Path

import httpx
import pytest

from core import database, key_manager
from core.log_format import JsonFormatter, setup_logging
from gateway import main as gateway_main
from scripts.mock_provider import create_app

ROOT = Path(__file__).resolve().parent.parent


# ---- /ready, startup and shutdown -----------------------------------------

@pytest.mark.asyncio
async def test_ready_follows_the_database_and_not_redis(raw_client, monkeypatch):
    monkeypatch.setattr(gateway_main, "_cache_status", "unavailable")
    response = await raw_client.get("/ready")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})

    async def broken():
        raise OSError("disk I/O error at /secret/path")
    monkeypatch.setattr(gateway_main, "get_db", broken)
    response = await raw_client.get("/ready")
    assert (response.status_code, response.json()) == (503, {"status": "unavailable"})
    assert (await raw_client.get("/health")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", "not-a-fernet-key"])
async def test_startup_reports_a_bad_encryption_key_and_shutdown_closes_the_database(
    clean_db, monkeypatch, caplog, key
):
    monkeypatch.setattr(key_manager.settings, "ENCRYPTION_KEY", key)
    monkeypatch.setattr(key_manager.settings, "GROQ_API_KEY", "")
    async with gateway_main.lifespan(gateway_main.app):
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert any("ENCRYPTION_KEY" in message for message in errors)
        assert "not-a-fernet-key" not in caplog.text
    # Left open, its thread keeps the process alive until Docker kills it.
    assert database._db_conn is None


# ---- JSON logs ------------------------------------------------------------

def test_json_logs_are_one_object_per_line_with_the_exception():
    try:
        raise ValueError("two\nlines")
    except ValueError as e:
        record = logging.LogRecord(
            "switchboard.x", logging.ERROR, __file__, 1, "Failed: %s", ("a\nb",),
            (type(e), e, e.__traceback__),
        )
    line = JsonFormatter().format(record)
    assert "\n" not in line
    entry = json.loads(line)
    assert (entry["level"], entry["logger"], entry["message"]) == (
        "ERROR", "switchboard.x", "Failed: a\nb")
    assert "ValueError: two\nlines" in entry["exception"]
    assert entry["time"].endswith("Z")


def test_json_format_reaches_uvicorns_own_handlers(monkeypatch):
    handlers = {name: logging.StreamHandler() for name in (None, "uvicorn", "uvicorn.access")}
    for name, handler in handlers.items():
        monkeypatch.setattr(logging.getLogger(name), "handlers", [handler])
    setup_logging("text")
    assert not any(isinstance(h.formatter, JsonFormatter) for h in handlers.values())
    setup_logging("json")
    assert all(isinstance(h.formatter, JsonFormatter) for h in handlers.values())


# ---- docker-entrypoint.sh -------------------------------------------------

@pytest.mark.parametrize("uid, chown_works", [(0, True), (0, False), (10001, True)])
def test_entrypoint_drops_root_and_execs_the_command(tmp_path, uid, chown_works):
    """With stand-ins for the tools it calls. CI runs it for real in the image."""
    log = tmp_path / "calls"
    for name, body in {
        "id": f"echo {uid}",
        "find": f'echo "find $*" >> {log}; exit {0 if chown_works else 1}',
        "setpriv": f'echo "setpriv $*" >> {log}; shift 3; exec "$@"',
    }.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)

    process = subprocess.Popen(
        ["sh", ROOT / "docker-entrypoint.sh", "sh", "-c", 'echo "$$ $1"; exit 7', "sh", "a  b"],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"}, stdout=subprocess.PIPE, text=True,
    )
    output, _ = process.communicate(timeout=10)

    # Same process id: the command replaced the entrypoint, so it receives its signals.
    assert output == f"{process.pid} a  b\n"
    assert process.returncode == 7
    calls = log.read_text().splitlines() if log.exists() else []
    if uid:
        assert calls == []
    else:
        assert calls[0].startswith("find /app/data ")
        assert calls[1].startswith(
            "setpriv --reuid=switchboard --regid=switchboard --init-groups sh -c")


# ---- scripts/mock_provider.py ---------------------------------------------
# Its use through a real gateway is covered by scripts/benchmark.py, which CI runs.

def _mock(**switches):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(**switches)), base_url="http://mock/v1")


CHAT = {"model": "any", "messages": [{"role": "user", "content": "hello there"}]}
TOOL = {"type": "function", "function": {"name": "get_weather", "parameters": {
    "type": "object", "required": ["city", "unit"],
    "properties": {"city": {"type": "string"}, "unit": {"enum": ["c", "f"]}, "x": {}},
}}}


def _chunks(response) -> list[dict]:
    events = response.text.strip().split("\n\n")
    assert events[-1] == "data: [DONE]"
    return [json.loads(event.removeprefix("data: ")) for event in events[:-1]]


@pytest.mark.asyncio
async def test_mock_streams_the_same_answer_it_gives_whole():
    async with _mock() as client:
        whole = (await client.post("/chat/completions", json=CHAT)).json()
        chunks = _chunks(await client.post("/chat/completions", json={
            **CHAT, "stream": True, "stream_options": {"include_usage": True}}))
    assert "hello there" in whole["choices"][0]["message"]["content"]
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks[:-1])
    assert text == whole["choices"][0]["message"]["content"]
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"] == whole["usage"]


@pytest.mark.asyncio
async def test_mock_calls_tools_until_they_are_answered():
    body = {**CHAT, "tools": [TOOL]}
    async with _mock() as client:
        whole = (await client.post("/chat/completions", json=body)).json()["choices"][0]
        chunks = _chunks(await client.post("/chat/completions", json={**body, "stream": True}))
        answered = (await client.post("/chat/completions", json={**body, "messages": [
            *CHAT["messages"], whole["message"],
            {"role": "tool", "tool_call_id": "x", "content": "sunny"},
        ]})).json()["choices"][0]
    expected = {"city": "example", "unit": "c"}
    assert whole["finish_reason"] == chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert json.loads(whole["message"]["tool_calls"][0]["function"]["arguments"]) == expected
    streamed = [c["choices"][0]["delta"]["tool_calls"][0]["function"] for c in chunks[:-1]]
    assert streamed[0]["name"] == "get_weather"
    assert json.loads("".join(part["arguments"] for part in streamed)) == expected
    assert answered["finish_reason"] == "stop"


@pytest.mark.asyncio
async def test_mock_switches_embeddings_and_models():
    async with _mock(rate_limit_rate=1) as client:
        limited = await client.post("/chat/completions", json=CHAT)
    assert limited.status_code == 429 and "retry-after" in limited.headers
    async with _mock(error_rate=1) as client:
        assert (await client.post("/chat/completions", json=CHAT)).status_code == 500
    async with _mock() as client:
        assert (await client.post("/chat/completions", json={"model": "x"})).status_code == 400
        assert (await client.get("/models")).json()["data"][0]["id"]
        data = (await client.post("/embeddings", json={
            "model": "x", "input": ["the red cat", "the red dog", "something else"]})).json()["data"]
    a, b, c = (item["embedding"] for item in data)

    def dot(x, y):
        return sum(p * q for p, q in zip(x, y))
    assert dot(a, a) == pytest.approx(1) and dot(a, b) > dot(a, c)
