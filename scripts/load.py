"""Load and short soak of the demo service on this machine, never a live one.

    uv run python scripts/load.py [--users 20] [--seconds 120]

It starts its own server on 127.0.0.1 in demo mode (no provider key, so no paid
call) and drives it with Locust through ``uvx``. Each caller uploads its own
document, asks about it and must only ever be shown its own text, while large
documents are uploaded and /healthz is probed. The run fails when a limit below
is passed or an uploaded file is left on disk.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
LOCUST = "locust==2.49.0"
# 95th percentile, milliseconds. "health" shows whether parsing stalls the whole service.
P95_MS = {"health": 500, "query": 1000, "upload": 3000, "upload large": 10000}
MIN_PER_SECOND = 10


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def peak_memory_mb(pid: int) -> int:
    status = Path(f"/proc/{pid}/status")
    if not status.exists():
        return 0
    line = next(line for line in status.read_text().splitlines() if line.startswith("VmHWM"))
    return int(line.split()[1]) // 1024


def main() -> int:
    parser = argparse.ArgumentParser(description="Load and soak the demo service locally.")
    parser.add_argument("--users", type=int, default=20)
    parser.add_argument("--seconds", type=int, default=120)
    args = parser.parse_args()
    uvx = shutil.which("uvx") or str(Path.home() / ".local/bin/uvx")
    port = free_port()
    base = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory() as tmp:
        uploads = Path(tmp) / "uploads"
        uploads.mkdir()
        server_env = {
            **os.environ,
            "TMPDIR": str(uploads),
            "OPENAI_API_KEY": "",
            "DOC_ASSISTANT_ALLOW_LIVE_PROVIDER": "",
            "SENTRY_DSN": "",
            "ANONYMIZED_TELEMETRY": "False",
            "DOC_ASSISTANT_ALLOW_LOOPBACK_HTTP": "1",
            # Every caller comes from 127.0.0.1; the per-client limit has its own tests.
            "DOC_ASSISTANT_DEMO_RATE_LIMIT_PER_MINUTE": "1000000",
        }
        command = [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)]
        server = subprocess.Popen([*command, "--log-level", "critical"], cwd=ROOT, env=server_env)
        try:
            for _ in range(200):
                try:
                    httpx.get(f"{base}/healthz", timeout=1).raise_for_status()
                    break
                except httpx.HTTPError:
                    time.sleep(0.1)
            out = Path(tmp) / "stats"
            command = [uvx, "--from", LOCUST, "locust", "--headless", "--only-summary"]
            command += ["-f", str(ROOT / "scripts" / "load_users.py")]
            command += ["-u", str(args.users), "-r", str(args.users)]
            command += ["-t", f"{args.seconds}s", "-s", "30", "--csv", str(out), "--host", base]
            run = subprocess.run(command, capture_output=True, text=True)
            memory = peak_memory_mb(server.pid)
            alive = server.poll() is None
        finally:
            server.terminate()
            server.wait(30)
        with open(f"{out}_stats.csv", newline="") as handle:
            stats = {row["Name"]: row for row in csv.DictReader(handle)}
        left = len(list(uploads.glob("ai-doc-*")))

    total = stats.pop("Aggregated")
    summary = {
        "users": args.users,
        "seconds": args.seconds,
        "cpus": os.cpu_count(),
        "requests": int(total["Request Count"]),
        "failures": int(total["Failure Count"]),
        "per_second": round(float(total["Requests/s"]), 1),
        "p95_ms": {name: int(row["95%"]) for name, row in sorted(stats.items())},
        "server_peak_memory_mb": memory,
        "uploads_left": left,
    }
    print(json.dumps(summary))
    problems = []
    if run.returncode or summary["failures"]:
        problems.append(f"failed requests:\n{run.stderr[-3000:]}")
    if summary["per_second"] < MIN_PER_SECOND:
        problems.append(f"only {summary['per_second']} requests a second")
    for name, limit in P95_MS.items():
        p95 = summary["p95_ms"].get(name)
        if p95 is None or p95 >= limit:
            problems.append(f"{name}: p95 {p95} ms, limit {limit} ms")
    if left:
        problems.append(f"{left} uploaded files left on disk")
    if not alive:
        problems.append("the server stopped")
    for problem in problems:
        print(f"LOAD FAILED: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
