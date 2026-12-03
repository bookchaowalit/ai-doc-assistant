"""Per-client limits and a durable UTC-day cap on provider-backed requests.

Live requests reserve both counters in one local SQLite transaction before any provider work.
Demo requests use a separate fixed-size in-memory table and make no provider calls.
"""

from __future__ import annotations

import hmac
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from access import configured_token

DAY_SECONDS = 24 * 60 * 60
MINUTE_SECONDS = 60

DEFAULT_DAILY_CAP = 200
DEFAULT_LIVE_PER_MINUTE = 10
DEFAULT_DEMO_PER_MINUTE = 30
APP_DIR = Path(__file__).resolve().parent
DEFAULT_BUDGET_DB = APP_DIR / "chroma-data" / "live-budget.sqlite3"


@dataclass(frozen=True)
class WindowCount:
    count: int
    reset_at: int  # epoch seconds when this window ends


class CounterCapacityReached(RuntimeError):
    def __init__(self, reset_at: int) -> None:
        super().__init__("All in-memory rate limit slots are in use.")
        self.reset_at = reset_at


class MemoryCounterStore:
    """Fixed-window counters with a bounded key table."""

    def __init__(self, max_keys: int = 5000) -> None:
        if max_keys < 1:
            raise ValueError("max_keys must be positive")
        self._counts: dict[str, WindowCount] = {}
        self._max_keys = max_keys
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._counts)

    def increment(self, key: str, window_seconds: int, now: float) -> WindowCount:
        index = int(now // window_seconds)
        reset_at = (index + 1) * window_seconds
        slot = f"{key}:{window_seconds}:{index}"
        with self._lock:
            entry = self._counts.get(slot)
            if entry is None:
                if len(self._counts) >= self._max_keys:
                    for k in [k for k, v in self._counts.items() if v.reset_at <= now]:
                        del self._counts[k]
                    if len(self._counts) >= self._max_keys:
                        raise CounterCapacityReached(min(value.reset_at for value in self._counts.values()))
                entry = WindowCount(0, reset_at)
            entry = WindowCount(entry.count + 1, entry.reset_at)
            self._counts[slot] = entry
            return entry


def parse_positive_int(value: str | None, default: int) -> int | None:
    """Positive integer from env, ``default`` when unset/blank, ``None`` when invalid."""
    if value is None or not value.strip():
        return default
    text = value.strip()
    if not text.isascii() or not text.isdecimal():
        return None
    try:
        number = int(text)
    except ValueError:
        return None
    return number if number > 0 else None


@dataclass(frozen=True)
class Decision:
    ok: bool
    status: int = 200
    detail: str = ""
    retry_after: int | None = None


def _retry_after(reset_at: int, now: float) -> int:
    return max(1, int(reset_at - now + 0.999))


def _current_count(database: sqlite3.Connection, bucket: str, reset_at: int) -> int:
    row = database.execute("SELECT used, reset_at FROM live_budget WHERE bucket = ?", (bucket,)).fetchone()
    if row is None:
        return 0
    used, saved_reset = row
    if not isinstance(used, int) or used < 0 or not isinstance(saved_reset, int):
        raise ValueError("The live budget contains an invalid counter.")
    if saved_reset > reset_at:
        raise ValueError("The live budget clock moved backwards.")
    return used if saved_reset == reset_at else 0


def _reserve_live_request(
    path: Path, token: str, client: str, per_minute: int, daily_cap: int, clock: Callable[[], float]
) -> Decision:
    with closing(sqlite3.connect(path, timeout=0.5)) as database, database:
        database.execute("PRAGMA synchronous = FULL")
        database.execute("BEGIN IMMEDIATE")
        database.execute("""
            CREATE TABLE IF NOT EXISTS live_budget (
                bucket TEXT PRIMARY KEY,
                reset_at INTEGER NOT NULL,
                used INTEGER NOT NULL CHECK (used >= 0)
            )
        """)
        # Lock wait can cross a minute or day boundary, so choose the window under the write lock.
        now = clock()
        minute_end = (int(now // MINUTE_SECONDS) + 1) * MINUTE_SECONDS
        day_end = (int(now // DAY_SECONDS) + 1) * DAY_SECONDS
        client_bucket = "client:" + hmac.digest(token.encode(), f"{day_end}:{client}".encode(), "sha256").hex()
        spent = _current_count(database, "daily", day_end)
        client_used = _current_count(database, client_bucket, minute_end)
        if client_used >= per_minute:
            return Decision(
                False, 429, "Too many requests. Wait a minute and try again.", _retry_after(minute_end, now)
            )
        if spent >= daily_cap:
            return Decision(
                False,
                429,
                "The daily AI request budget is used up. Try again tomorrow (UTC).",
                _retry_after(day_end, now),
            )
        database.execute("DELETE FROM live_budget WHERE bucket != 'daily' AND reset_at <= ?", (now,))
        database.executemany(
            """
            INSERT INTO live_budget (bucket, reset_at, used) VALUES (?, ?, ?)
            ON CONFLICT(bucket) DO UPDATE SET reset_at = excluded.reset_at, used = excluded.used
            """,
            [("daily", day_end, spent + 1), (client_bucket, minute_end, client_used + 1)],
        )
        return Decision(True)


def check_limits(
    store: MemoryCounterStore,
    client: str,
    mode: str,
    env: Mapping[str, str],
    *,
    clock: Callable[[], float] = time.time,
) -> Decision:
    if mode == "live":
        per_minute = parse_positive_int(env.get("DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE"), DEFAULT_LIVE_PER_MINUTE)
        daily_cap = parse_positive_int(env.get("DOC_ASSISTANT_DAILY_REQUEST_CAP"), DEFAULT_DAILY_CAP)
        token = configured_token(env)
        if per_minute is None or daily_cap is None or token is None:
            return Decision(False, 503, "AI requests are paused: the request limits are misconfigured.")
        configured_path = env.get("DOC_ASSISTANT_BUDGET_DB", "").strip()
        try:
            path = APP_DIR / configured_path if configured_path else DEFAULT_BUDGET_DB
            if not configured_path:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            return _reserve_live_request(path, token, client, per_minute, daily_cap, clock)
        except (OSError, ValueError, sqlite3.Error):
            return Decision(False, 503, "AI requests are paused: the request budget is unavailable.")

    per_minute = parse_positive_int(env.get("DOC_ASSISTANT_DEMO_RATE_LIMIT_PER_MINUTE"), DEFAULT_DEMO_PER_MINUTE)
    if per_minute is None:
        return Decision(False, 503, "Demo requests are paused: the rate limit is misconfigured.")
    now = clock()
    try:
        window = store.increment(client, MINUTE_SECONDS, now)
    except CounterCapacityReached as exc:
        return Decision(False, 429, "Demo request limits are busy. Try again shortly.", _retry_after(exc.reset_at, now))
    if window.count > per_minute:
        return Decision(
            False, 429, "Too many requests. Wait a minute and try again.", _retry_after(window.reset_at, now)
        )
    return Decision(True)
