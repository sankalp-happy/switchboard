"""
What does SwitchBoard itself add to a request?

Starts a mock provider and a real gateway on free local ports, with a temporary database and
throwaway secrets, sends the same requests to both, and prints the difference. The mock
answers at once, so nearly all of the gateway's figure is its own work. Nothing leaves this
machine, and your .env and database are not touched.

    python scripts/benchmark.py
    python scripts/benchmark.py --requests 1000 --concurrency 1 20 100

The load generator, the gateway and the mock share this machine's cores, so compare runs on
the same machine only.
"""

import argparse
import asyncio
import json
import os
import secrets
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parent.parent
WARMUP = 20


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def server(name: str, args: list, url: str, tmp: str, env: dict):
    """Run a server until the block ends, however it ends."""
    log = Path(tmp, f"{name}.log")
    with log.open("wb") as out:
        process = subprocess.Popen(
            [sys.executable, *args], cwd=tmp, env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        for _ in range(150):
            if process.poll() is not None:
                break
            try:
                if httpx.get(url, trust_env=False).is_success:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.2)
        else:
            process.terminate()
        if process.poll() is not None:
            sys.exit(f"The {name} did not start:\n{log.read_text()[-3000:]}")
        yield
    finally:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


async def send(reader, writer, request: bytes) -> tuple[float, float]:
    """
    One request on an open connection: seconds to the first byte of the body, and to the last.
    Written out by hand because an HTTP library here would cost as much as what is measured.
    """
    start = time.perf_counter()
    writer.write(request)
    head = (await reader.readuntil(b"\r\n\r\n")).lower()
    first = None
    if b"transfer-encoding: chunked" in head:
        body = b""
        while size := int(await reader.readline(), 16):
            body += (await reader.readexactly(size + 2))[:-2]
            first = first or time.perf_counter()
        await reader.readline()
    else:
        length = head.split(b"content-length:")[1].split(b"\r\n")[0]
        body = await reader.readexactly(int(length))
    end = time.perf_counter()
    if b" 200 " not in head.split(b"\r\n")[0] or b'"error"' in body:
        raise RuntimeError(f"A request failed: {head.splitlines()[0]!r} {body[:300]!r}")
    if b"x-cache: hit" in head:
        raise RuntimeError("A request was answered from the cache, so it measured nothing")
    return (first or end) - start, end - start


async def run(port: int, token: str, stream: bool, concurrency: int, requests: int) -> dict:
    """Closed loop: each connection sends its next request when the last one is answered."""
    def request() -> bytes:
        body = json.dumps({
            "model": "mock-small", "stream": stream,
            # Unique, or the gateway's cache could answer.
            "messages": [{"role": "user", "content": f"{secrets.token_hex(8)} " + "word " * 20}],
        }).encode()
        return (f"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n\r\n").encode() + body

    async def connection(count: int) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            for _ in range(count):
                results.append(await send(reader, writer, request()))
        finally:
            writer.close()

    results: list = []
    await connection(WARMUP)
    results.clear()
    start = time.perf_counter()
    async with asyncio.TaskGroup() as group:
        for i in range(concurrency):
            group.create_task(connection(requests // concurrency + (i < requests % concurrency)))
    seconds = time.perf_counter() - start

    def percentiles(values) -> list[float]:
        cuts = statistics.quantiles((v * 1000 for v in values), n=100, method="inclusive")
        return [cuts[49], cuts[94], cuts[98]]

    return {"rps": len(results) / seconds, "total": percentiles(r[1] for r in results),
            "first": percentiles(r[0] for r in results)}


def show(label: str, rps: float | None, values: list[float]) -> None:
    rate = f"{rps:9.0f}" if rps else " " * 9
    print(f"  {label:<24}{rate}" + "".join(f"{v:10.2f}" for v in values))


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--requests", type=int, default=500, help="per measurement")
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 10, 50])
    parser.add_argument("--redis-url", help="default: no Redis, so no cache")
    args = parser.parse_args()
    if args.requests < 2 or min(args.concurrency) < 1:
        parser.error("--requests must be at least 2 and --concurrency at least 1")
    # So that a `kill` also runs the cleanup.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    admin, client = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    mock_port, port = free_port(), free_port()
    mock_url, url = f"http://127.0.0.1:{mock_port}", f"http://127.0.0.1:{port}"
    # Built from nothing, and run in an empty folder, so no proxy, provider key or .env leaks in.
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ROOT)}
    with tempfile.TemporaryDirectory(prefix="switchboard-benchmark-") as tmp:
        gateway_env = env | {
            "SQLITE_DB_PATH": str(Path(tmp, "benchmark.db")),
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "ADMIN_TOKENS": admin, "CLIENT_TOKENS": client,
            "REDIS_URL": args.redis_url or "redis://127.0.0.1:1/0",
            "SWITCHBOARD_PROVIDER": "mock",
        }
        mock = [str(ROOT / "scripts/mock_provider.py"), "--port", str(mock_port),
                "--chunk-delay-ms", "0"]
        gateway = ["-m", "uvicorn", "gateway.main:app", "--port", str(port)]
        with (server("mock provider", mock, f"{mock_url}/v1/models", tmp, env),
              server("gateway", gateway, f"{url}/health", tmp, gateway_env)):
            with httpx.Client(base_url=url, trust_env=False,
                              headers={"Authorization": f"Bearer {admin}"}) as api:
                for path, body in (
                    ("/admin/providers", {"name": "mock", "base_url": f"{mock_url}/v1"}),
                    ("/admin/keys", {"provider": "mock", "api_key": "benchmark"}),
                ):
                    api.post(path, json=body).raise_for_status()

            print(f"{args.requests} requests per row. Latencies in milliseconds; 'added' is the "
                  "difference between the two rows' percentiles.")
            for stream in (False, True):
                for concurrency in args.concurrency:
                    print(f"\n{'Streaming' if stream else 'Not streaming'}, {concurrency} at a time"
                          f"\n  {'':<24}{'req/s':>9}{'p50':>10}{'p95':>10}{'p99':>10}")
                    direct, through = (
                        asyncio.run(run(p, client, stream, concurrency, args.requests))
                        for p in (mock_port, port)
                    )
                    for key, name in (("first", "first chunk"), ("total", "whole answer")):
                        if key == "first" and not stream:
                            continue
                        suffix = f", {name}" if stream else ""
                        rps = key == "total"
                        show(f"direct{suffix}", direct["rps"] if rps else None, direct[key])
                        show(f"gateway{suffix}", through["rps"] if rps else None, through[key])
                        show(f"added{suffix}", None,
                             [b - a for a, b in zip(direct[key], through[key])])


if __name__ == "__main__":
    main()
