"""
The whole product on one local port, without Docker, Redis or a provider key.

    python scripts/demo.py            # then open the link it prints

Runs the real gateway and dashboard against scripts/mock_provider.py, sets up a route and a
client token, and keeps a little traffic flowing so the charts have something to show. The
database is temporary and your .env is not used. Set REDIS_URL to see cache hits too.
"""

import argparse
import os
import random
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parent.parent
QUESTIONS = ["What is a circuit breaker?", "Name three rivers.", "Why is the sky blue?",
             "Summarise the last release.", "Translate 'good morning' to Hindi."]


def seed_and_send(base: str, admin: str, upstream: str) -> None:
    with httpx.Client(base_url=base, timeout=30, headers={"Authorization": f"Bearer {admin}"}) as http:
        while True:
            try:
                http.get("/ready").raise_for_status()
                httpx.get(f"{upstream}/v1/models").raise_for_status()
                break
            except httpx.HTTPError:
                time.sleep(0.2)

        def call(method: str, path: str, **body):
            return http.request(method, f"/admin/{path}", json=body).raise_for_status().json()

        # `flaky` is an address where nothing listens, so the route has something to survive.
        for name, url in (("mock", f"{upstream}/v1"), ("flaky", "http://127.0.0.1:9/v1")):
            call("POST", "providers", name=name, base_url=url)
            call("POST", "keys", provider=name, api_key="demo-key", label=f"{name} demo")
        # Every model used below, because a client with a budget can only use those with a price.
        for name, model in (("mock", "mock-small"), ("mock", "mock-large"), ("flaky", "any")):
            call("PUT", "prices", provider=name, model=model, input_per_mtok=2, output_per_mtok=8)
        call("PUT", "routes/fast", targets=[{"provider": "flaky", "model": "any"},
                                            {"provider": "mock", "model": "mock-small"}])
        apps = [call("POST", "clients", name="support-bot", budget_usd=5)["token"],
                call("POST", "clients", name="batch-jobs", rpm_limit=10)["token"]]

        while True:
            http.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {random.choice(apps)}"},
                json={"model": random.choice(["fast", "mock/mock-small", "mock/mock-large"]),
                      "stream": random.random() < 0.5,
                      "messages": [{"role": "user", "content": random.choice(QUESTIONS)}]},
            )
            time.sleep(random.uniform(0.3, 2))


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--mock-port", type=int, default=9000)
    args = parser.parse_args()

    admin = secrets.token_urlsafe(16)
    with tempfile.TemporaryDirectory() as tmp:
        # Real environment variables win over .env, so nothing in it reaches the demo.
        os.environ.update(
            SQLITE_DB_PATH=f"{tmp}/demo.db", ENCRYPTION_KEY=Fernet.generate_key().decode(),
            ADMIN_TOKENS=admin, CLIENT_TOKENS=secrets.token_urlsafe(16),
            GROQ_API_KEY="", GOOGLE_API_KEY="", ANTHROPIC_API_KEY="",
            REDIS_URL=os.environ.get("REDIS_URL", "redis://127.0.0.1:9/0"),
        )
        sys.path.insert(0, str(ROOT))
        from fastapi.staticfiles import StaticFiles
        from gateway.main import app
        # Last, so it only answers what no route does. nginx does this job in Docker.
        app.mount("/", StaticFiles(directory=ROOT / "vis", html=True))

        # uvicorn hands a SIGTERM on after its own shutdown; this makes it reach `finally`.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit())
        mock = subprocess.Popen([
            sys.executable, str(ROOT / "scripts" / "mock_provider.py"), "--port", str(args.mock_port),
            "--latency-ms", "150", "--error-rate", "0.03", "--rate-limit-rate", "0.03",
        ])
        base = f"http://127.0.0.1:{args.port}"
        print(f"\n  Dashboard:    {base}\n  Admin token:  {admin}\n", flush=True)
        try:
            threading.Thread(
                target=seed_and_send, args=(base, admin, f"http://127.0.0.1:{args.mock_port}"), daemon=True
            ).start()
            uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
        finally:
            mock.terminate()
            mock.wait()


if __name__ == "__main__":
    main()
