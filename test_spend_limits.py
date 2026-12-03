"""Rate limit and daily spend cap: provider calls are bounded and fail closed."""

import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

with (
    patch("dotenv.load_dotenv"),
    patch.dict(os.environ, {"OPENAI_API_KEY": "", "ANONYMIZED_TELEMETRY": "False"}),
):
    import limits
    import main
    from limits import DAY_SECONDS, MemoryCounterStore, check_limits, parse_positive_int

TOKEN = "s" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}
QUESTION = "What is the refund policy?"
DOCUMENT = Path(__file__).with_name("sample-documents") / "company-policy.txt"
LIVE_RESULT = {
    "answer": "live",
    "sources": [],
    "confidence": 0.5,
    "latency_ms": 1,
    "cost_usd": 0.0,
    "grounded": False,
}


class SpendLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        budget_dir = TemporaryDirectory()
        self.addCleanup(budget_dir.cleanup)
        self.budget_db = Path(budget_dir.name) / "budget.sqlite3"
        self.env = {
            "OPENAI_API_KEY": "synthetic-not-a-real-key",
            "DOC_ASSISTANT_ACCESS_TOKEN": TOKEN,
            "DOC_ASSISTANT_ALLOW_LIVE_PROVIDER": "1",
            "DOC_ASSISTANT_DAILY_REQUEST_CAP": "3",
            "DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE": "2",
            "DOC_ASSISTANT_DEMO_RATE_LIMIT_PER_MINUTE": "2",
            "DOC_ASSISTANT_BUDGET_DB": str(self.budget_db),
        }
        env = patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)
        main.reset_runtime_state()
        self.client = TestClient(main.app)
        live = patch.object(main.rag_engine, "query", return_value=LIVE_RESULT)
        self.live_query = live.start()
        self.addCleanup(live.stop)

    def _ask(self, headers: dict[str, str] | None = None):
        return self.client.post("/query", json={"question": QUESTION}, headers=headers or {})

    def test_per_client_rate_limit_returns_429_with_retry_after(self) -> None:
        self.assertEqual(self._ask(AUTH).status_code, 200)
        self.assertEqual(self._ask(AUTH).status_code, 200)
        blocked = self._ask(AUTH)
        self.assertEqual(blocked.status_code, 429)
        self.assertGreaterEqual(int(blocked.headers["Retry-After"]), 1)
        self.assertEqual(self.live_query.call_count, 2)

    def test_demo_traffic_is_rate_limited_too(self) -> None:
        self._ask()
        self._ask()
        self.assertEqual(self._ask().status_code, 429)
        self.live_query.assert_not_called()

    def test_daily_cap_stops_provider_calls_for_everyone(self) -> None:
        with patch.dict(os.environ, {"DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE": "100"}):
            for _ in range(3):
                self.assertEqual(self._ask(AUTH).status_code, 200)
            capped = self._ask(AUTH)
        self.assertEqual(capped.status_code, 429)
        self.assertIn("daily", capped.json()["detail"].lower())
        self.assertEqual(self.live_query.call_count, 3)

    def test_misconfigured_cap_fails_closed(self) -> None:
        for bad in ("abc", "0", "-5", "1.5"):
            with self.subTest(cap=bad), patch.dict(os.environ, {"DOC_ASSISTANT_DAILY_REQUEST_CAP": bad}):
                main.reset_runtime_state()
                self.assertEqual(self._ask(AUTH).status_code, 503)
        self.live_query.assert_not_called()

    def test_live_upload_counts_against_the_daily_cap(self) -> None:
        with (
            patch.dict(
                os.environ, {"DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE": "100", "DOC_ASSISTANT_DAILY_REQUEST_CAP": "1"}
            ),
            patch.object(main.rag_engine, "ingest_chunks") as ingest,
        ):
            files = {"file": (DOCUMENT.name, DOCUMENT.read_bytes(), "text/plain")}
            first = self.client.post("/upload", files=files, headers=AUTH)
            second = self.client.post("/upload", files=files, headers=AUTH)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        self.assertEqual(ingest.call_count, 1)

    def test_daily_limit_survives_reset_of_process_state(self) -> None:
        with patch.dict(os.environ, {"DOC_ASSISTANT_DAILY_REQUEST_CAP": "1"}):
            self.assertEqual(self._ask(AUTH).status_code, 200)
            main.reset_runtime_state()
            capped = self._ask(AUTH)
        self.assertEqual(capped.status_code, 429)
        self.assertIn("daily", capped.json()["detail"].lower())
        self.assertEqual(self.live_query.call_count, 1)

    def test_live_client_minute_limit_survives_reset_of_process_state(self) -> None:
        with patch.dict(os.environ, {"DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE": "1"}):
            self.assertEqual(self._ask(AUTH).status_code, 200)
            main.reset_runtime_state()
            self.assertEqual(self._ask(AUTH).status_code, 429)
        self.assertEqual(self.live_query.call_count, 1)

    def test_unavailable_live_budget_blocks_provider_and_keeps_demo_available(self) -> None:
        bad_location = self.budget_db.parent / "absent-volume" / "budget.sqlite3"
        with patch.dict(os.environ, {"DOC_ASSISTANT_BUDGET_DB": str(bad_location)}):
            blocked = self._ask(AUTH)
            self.assertEqual(blocked.status_code, 503)
            self.assertIn("budget", blocked.json()["detail"].lower())
            self.assertNotIn(str(bad_location), blocked.text)
            self.assertEqual(self._ask().status_code, 200)
        self.live_query.assert_not_called()
        self.assertFalse(bad_location.parent.exists())

    def test_readable_budget_in_use_fails_closed_and_recovers(self) -> None:
        self.assertEqual(self._ask(AUTH).status_code, 200)
        with closing(sqlite3.connect(self.budget_db)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            self.assertEqual(self._ask(AUTH).status_code, 503)
            lock.rollback()
        self.assertEqual(self._ask(AUTH).status_code, 200)
        self.assertEqual(self.live_query.call_count, 2)

    def test_counters_use_utc_days_and_reject_a_backward_clock(self) -> None:
        def status_at(client: str, now: float) -> int:
            return check_limits(MemoryCounterStore(), client, "live", os.environ, clock=lambda: now).status

        with patch.dict(os.environ, {"DOC_ASSISTANT_DAILY_REQUEST_CAP": "1"}):
            self.assertEqual(status_at("client-a", DAY_SECONDS - 1), 200)
            self.assertEqual(status_at("client-b", DAY_SECONDS - 1), 429)
            self.assertEqual(status_at("client-b", DAY_SECONDS), 200)
            self.assertEqual(status_at("client-c", DAY_SECONDS - 1), 503)
        self.live_query.assert_not_called()

    def test_demo_capacity_preserves_active_windows_and_the_live_cap(self) -> None:
        store = MemoryCounterStore(max_keys=1)
        with patch.dict(
            os.environ, {"DOC_ASSISTANT_DAILY_REQUEST_CAP": "1", "DOC_ASSISTANT_DEMO_RATE_LIMIT_PER_MINUTE": "1"}
        ):
            self.assertEqual(check_limits(store, "existing", "demo", os.environ, clock=lambda: 30).status, 200)
            self.assertEqual(check_limits(store, "second", "demo", os.environ, clock=lambda: 30).status, 429)
            self.assertEqual(check_limits(store, "live", "live", os.environ, clock=lambda: 30).status, 200)
            self.assertEqual(check_limits(store, "existing", "demo", os.environ, clock=lambda: 30).status, 429)
            self.assertEqual(check_limits(store, "live", "live", os.environ, clock=lambda: 30).status, 429)
            self.assertEqual(check_limits(store, "second", "demo", os.environ, clock=lambda: 60).status, 200)
        self.live_query.assert_not_called()

    def test_live_budget_chooses_its_window_after_it_acquires_the_write_lock(self) -> None:
        def clock() -> float:
            with closing(sqlite3.connect(self.budget_db, timeout=0)) as other:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("BEGIN IMMEDIATE")
            return DAY_SECONDS

        self.assertEqual(check_limits(MemoryCounterStore(), "client", "live", os.environ, clock=clock).status, 200)

    def test_budget_database_omits_raw_client_and_token(self) -> None:
        client = TestClient(main.app, client=("192.0.2.30", 45550))
        self.assertEqual(client.post("/query", json={"question": QUESTION}, headers=AUTH).status_code, 200)
        content = self.budget_db.read_bytes()
        self.assertNotIn(b"192.0.2.30", content)
        self.assertNotIn(TOKEN.encode(), content)
        self.assertNotIn(QUESTION.encode(), content)

    def test_default_budget_has_a_writable_data_directory(self) -> None:
        default_db = self.budget_db.parent / "chroma-data" / "live-budget.sqlite3"
        with (
            patch.dict(os.environ, {"DOC_ASSISTANT_BUDGET_DB": ""}),
            patch.object(limits, "DEFAULT_BUDGET_DB", default_db),
        ):
            self.assertEqual(self._ask(AUTH).status_code, 200)
        self.assertTrue(default_db.is_file())

    def test_relative_budget_path_is_relative_to_the_app_directory(self) -> None:
        with (
            patch.dict(os.environ, {"DOC_ASSISTANT_BUDGET_DB": "local.sqlite3"}),
            patch.object(limits, "APP_DIR", self.budget_db.parent),
        ):
            self.assertEqual(self._ask(AUTH).status_code, 200)
        self.assertTrue((self.budget_db.parent / "local.sqlite3").is_file())

    def test_live_budget_rejects_a_corrupt_non_integer_counter(self) -> None:
        self.assertEqual(self._ask(AUTH).status_code, 200)
        with closing(sqlite3.connect(self.budget_db)) as conn, conn:
            conn.execute("UPDATE live_budget SET used = 0.5 WHERE bucket = 'daily'")
        self.assertEqual(self._ask(AUTH).status_code, 503)
        self.assertEqual(self.live_query.call_count, 1)


class CounterStoreTests(unittest.TestCase):
    def test_fixed_window_resets(self) -> None:
        store = MemoryCounterStore()
        self.assertEqual(store.increment("k", 60, now=0).count, 1)
        self.assertEqual(store.increment("k", 60, now=59).count, 2)
        fresh = store.increment("k", 60, now=60)
        self.assertEqual(fresh.count, 1)
        self.assertEqual(fresh.reset_at, 120)

    def test_daily_window_is_utc_day(self) -> None:
        store = MemoryCounterStore()
        self.assertEqual(store.increment("d", DAY_SECONDS, now=DAY_SECONDS - 1).reset_at, DAY_SECONDS)

    def test_key_table_is_bounded(self) -> None:
        store = MemoryCounterStore(max_keys=3)
        for i in range(3):
            store.increment(f"k{i}", 60, now=0)
        decision = check_limits(store, "k3", "demo", {}, clock=lambda: 0)
        self.assertEqual(decision.status, 429)
        self.assertEqual(decision.retry_after, 60)
        self.assertEqual(store.increment("k0", 60, now=0).count, 2)
        self.assertLessEqual(len(store), 3)

    def test_parse_positive_int(self) -> None:
        self.assertEqual(parse_positive_int(None, 7), 7)
        self.assertEqual(parse_positive_int(" ", 7), 7)
        self.assertEqual(parse_positive_int("12", 7), 12)
        for bad in ("0", "-1", "x", "1.5", "²", "9" * 5000):
            self.assertIsNone(parse_positive_int(bad, 7))


if __name__ == "__main__":
    unittest.main()
