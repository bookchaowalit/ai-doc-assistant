"""The exact edges of the spend limits, which mutation testing showed unchecked."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import FrozenInstanceError
from pathlib import Path

from limits import (
    CounterCapacityReached,
    Decision,
    MemoryCounterStore,
    WindowCount,
    check_limits,
    parse_positive_int,
)

DAY = 86_400
NOON = 20_000 * DAY + DAY // 2  # a UTC noon, on a whole minute
BASE = {"DOC_ASSISTANT_ACCESS_TOKEN": "s" * 32}


class LiveEdges(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "budget.sqlite3")
        self.store = MemoryCounterStore()

    def ask(self, now: float, client: str = "a", **env: str) -> Decision:
        settings = {**BASE, "DOC_ASSISTANT_BUDGET_DB": self.path, **env}
        return check_limits(self.store, client, "live", settings, clock=lambda: now)

    def test_without_settings_a_client_gets_ten_a_minute_and_everyone_two_hundred_a_day(self) -> None:
        self.assertEqual([self.ask(NOON).ok for _ in range(11)], [True] * 10 + [False])
        for minute in range(1, 20):
            self.assertTrue(all(self.ask(NOON + 60 * minute).ok for _ in range(10)))
        refused = self.ask(NOON + 1200, "b")
        self.assertEqual((refused.ok, refused.status, refused.retry_after), (False, 429, DAY // 2 - 1200))

    def test_a_refusal_says_how_long_to_wait_rounded_up(self) -> None:
        env = {"DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE": "1", "DOC_ASSISTANT_DAILY_REQUEST_CAP": "2"}
        self.assertTrue(self.ask(NOON + 10, **env).ok)
        self.assertEqual(self.ask(NOON + 30.5, **env).retry_after, 30)
        self.assertTrue(self.ask(NOON + 60, **env).ok)
        self.assertEqual(self.ask(NOON + 120, **env).retry_after, DAY // 2 - 120)
        self.assertEqual(self.ask(NOON + DAY // 2 - 0.0001, **env).retry_after, 1)
        self.assertTrue(self.ask(NOON + DAY // 2, **env).ok)  # midnight UTC

    def test_a_spoiled_counter_stops_paid_calls(self) -> None:
        self.assertTrue(self.ask(NOON).ok)
        daily = "WHERE bucket = 'daily'"
        for spoil in (
            f"UPDATE live_budget SET used = 'x' {daily}",
            f"UPDATE live_budget SET reset_at = 'x' {daily}",
            f"UPDATE live_budget SET reset_at = 1000000000000 {daily}",
        ):
            with closing(sqlite3.connect(self.path)) as database, database:
                database.execute("PRAGMA ignore_check_constraints = ON")
                database.execute("UPDATE live_budget SET used = 1, reset_at = ?", (20_001 * DAY,))
                database.execute(spoil)
            self.assertEqual(self.ask(NOON).status, 503, spoil)

    def test_a_missing_default_folder_is_not_made_for_a_chosen_path(self) -> None:
        missing = Path(self.path).parent / "not-there" / "budget.sqlite3"
        refused = self.ask(NOON, DOC_ASSISTANT_BUDGET_DB=str(missing))
        self.assertEqual((refused.status, missing.parent.exists()), (503, False))


class DemoEdges(unittest.TestCase):
    def ask(self, store: MemoryCounterStore, client: str, now: float, **env: str) -> Decision:
        return check_limits(store, client, "demo", env, clock=lambda: now)

    def test_without_settings_a_demo_client_gets_thirty_a_minute(self) -> None:
        store = MemoryCounterStore()
        self.assertEqual([self.ask(store, "a", NOON).ok for _ in range(31)], [True] * 30 + [False])
        self.assertEqual(self.ask(store, "a", NOON + 15).retry_after, 45)
        self.assertTrue(self.ask(store, "a", NOON + 60).ok)

    def test_a_misconfigured_demo_limit_refuses(self) -> None:
        refused = self.ask(MemoryCounterStore(), "a", NOON, DOC_ASSISTANT_DEMO_RATE_LIMIT_PER_MINUTE="0")
        self.assertEqual((refused.ok, refused.status), (False, 503))

    def test_a_full_table_refuses_new_callers_until_a_window_ends(self) -> None:
        store = MemoryCounterStore(max_keys=2)
        self.ask(store, "a", NOON)
        self.ask(store, "b", NOON + 1)
        busy = self.ask(store, "c", NOON + 20)
        self.assertEqual((busy.status, busy.retry_after), (429, 40))
        self.assertTrue(self.ask(store, "c", NOON + 60).ok)
        self.assertEqual(len(store), 1)  # the ended windows were dropped

    def test_the_table_holds_five_thousand_callers_by_default(self) -> None:
        store = MemoryCounterStore()
        for n in range(5000):
            store.increment(str(n), 60, NOON)
        with self.assertRaises(CounterCapacityReached):
            store.increment("one more", 60, NOON)
        self.assertEqual(store.increment("0", 60, NOON), WindowCount(2, NOON + 60))

    def test_sizes_and_answers_cannot_be_changed_or_nonsense(self) -> None:
        with self.assertRaises(ValueError):
            MemoryCounterStore(max_keys=0)
        self.assertEqual(len(MemoryCounterStore(max_keys=1)), 0)
        for text in ("0", "-1", "1.5", "๑๒", "ten"):
            self.assertIsNone(parse_positive_int(text, 7), text)
        self.assertEqual(parse_positive_int("1", 7), 1)
        with self.assertRaises(FrozenInstanceError):
            Decision(True).ok = False  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            WindowCount(1, 1).count = 0  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
