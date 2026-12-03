"""Open-relay regression: only callers holding the access token may spend the provider key.

Everyone else gets demo mode, which answers from a local index and never calls a provider.
All tests are offline: the live engine is mocked, no OpenAI request is made.
"""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

with (
    patch("dotenv.load_dotenv"),
    patch.dict(os.environ, {"OPENAI_API_KEY": "", "ANONYMIZED_TELEMETRY": "False"}),
):
    import main

TOKEN = "t" * 32
LIVE_RESULT = {
    "answer": "live answer",
    "sources": [{"source": "fixture.txt", "chunk_id": 0}],
    "confidence": 0.9,
    "latency_ms": 1,
    "cost_usd": 0.001,
    "grounded": True,
}


class AccessGateTests(unittest.TestCase):
    def setUp(self) -> None:
        budget_dir = TemporaryDirectory()
        self.addCleanup(budget_dir.cleanup)
        env = patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "synthetic-not-a-real-key",
                "DOC_ASSISTANT_ACCESS_TOKEN": TOKEN,
                "DOC_ASSISTANT_ALLOW_LIVE_PROVIDER": "1",
                "DOC_ASSISTANT_DAILY_REQUEST_CAP": "100",
                "DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE": "100",
                "DOC_ASSISTANT_BUDGET_DB": str(Path(budget_dir.name) / "budget.sqlite3"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        main.reset_runtime_state()
        self.client = TestClient(main.app, base_url="https://testserver")
        live_query = patch.object(main.rag_engine, "query", return_value=LIVE_RESULT)
        live_ingest = patch.object(main.rag_engine, "ingest_chunks")
        self.live_query = live_query.start()
        self.live_ingest = live_ingest.start()
        self.addCleanup(live_query.stop)
        self.addCleanup(live_ingest.stop)

    def _query(self, headers: dict[str, str] | None = None):
        return self.client.post("/query", json={"question": "What is the refund policy?"}, headers=headers or {})

    def test_anonymous_query_never_reaches_the_provider(self) -> None:
        response = self._query()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["mode"], "demo")
        self.assertEqual(response.json()["cost_usd"], 0)
        self.live_query.assert_not_called()

    def test_wrong_or_malformed_token_gets_demo(self) -> None:
        for header in (f"Bearer {'x' * 32}", TOKEN, f"Basic {TOKEN}", f"Bearer {TOKEN}extra"):
            with self.subTest(header=header):
                response = self._query({"Authorization": header})
                self.assertEqual(response.json()["mode"], "demo")
        self.live_query.assert_not_called()

    def test_valid_token_uses_live_engine(self) -> None:
        response = self._query({"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["mode"], "live")
        self.assertEqual(response.json()["answer"], "live answer")
        self.live_query.assert_called_once()

    def test_unset_or_short_server_token_fails_closed(self) -> None:
        for configured in ("", "short-token"):
            with (
                self.subTest(configured=configured),
                patch.dict(os.environ, {"DOC_ASSISTANT_ACCESS_TOKEN": configured}),
            ):
                response = self._query({"Authorization": f"Bearer {configured}"})
                self.assertEqual(response.json()["mode"], "demo")
        self.live_query.assert_not_called()

    def test_anonymous_upload_is_indexed_locally_and_answerable_in_demo(self) -> None:
        upload = self.client.post(
            "/upload",
            files={"file": ("policy.txt", b"Refunds are paid within 14 days of a written request.", "text/plain")},
        )
        self.assertEqual(upload.status_code, 200)
        self.assertEqual(upload.json()["mode"], "demo")
        self.live_ingest.assert_not_called()

        answer = self.client.post("/query", json={"question": "How many days until refunds are paid?"})
        body = answer.json()
        self.assertEqual(body["mode"], "demo")
        self.assertTrue(body["grounded"])
        self.assertEqual(body["sources"][0]["source"], "policy.txt")
        self.assertIn("14 days", body["answer"])
        self.live_query.assert_not_called()

    def test_stats_follow_the_callers_mode(self) -> None:
        self.client.post("/upload", files={"file": ("a.txt", b"demo document text", "text/plain")})
        self.assertEqual(self.client.get("/stats").json()["total_documents"], 1)
        live = self.client.get("/stats", headers={"Authorization": f"Bearer {TOKEN}"}).json()
        self.assertEqual(live["total_documents"], main.rag_engine.total_documents)

    def test_each_browser_starts_with_an_empty_demo_index(self) -> None:
        second = TestClient(main.app, base_url="https://testserver")
        upload = self.client.post("/upload", files={"file": ("policy.txt", b"Refund period is 14 days.", "text/plain")})
        self.assertEqual(upload.status_code, 200)
        self.assertEqual(second.get("/stats").json()["total_documents"], 0)
        second_upload = second.post(
            "/upload", files={"file": ("policy.txt", b"Refund period is 30 days.", "text/plain")}
        )
        self.assertEqual(second_upload.status_code, 200)

        for client, period in ((self.client, "14 days"), (second, "30 days")):
            with self.subTest(period=period):
                answer = client.post("/query", json={"question": "What is the refund period?"})
                self.assertEqual(answer.status_code, 200)
                self.assertIn(period, answer.json()["answer"])
                self.assertIn("no-store", answer.headers["Cache-Control"])
                stats = client.get("/stats")
                self.assertEqual(stats.json()["total_documents"], 1)
                self.assertIn("no-store", stats.headers["Cache-Control"])
        self.live_query.assert_not_called()
        self.live_ingest.assert_not_called()

        cookie = upload.headers["Set-Cookie"].lower()
        self.assertTrue(cookie.startswith("__host-"))
        for attribute in ("httponly", "secure", "samesite=strict", "path=/", "max-age=3600"):
            self.assertIn(attribute, cookie)
        self.assertNotIn("domain=", cookie)

    def test_http_loopback_demo_can_still_upload_and_query(self) -> None:
        local = TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 45000))
        with patch.dict(os.environ, {"DOC_ASSISTANT_ALLOW_LOOPBACK_HTTP": "1"}):
            result = local.post("/upload", files={"file": ("local.txt", b"Garden opens at ten.", "text/plain")})
            self.assertEqual(result.status_code, 200)
            cookie = result.headers["Set-Cookie"].lower()
            self.assertIn("httponly", cookie)
            self.assertNotIn("; secure", cookie)
            answer = local.post("/query", json={"question": "When does the garden open?"})
            self.assertTrue(answer.json()["grounded"])

    def test_plain_http_needs_explicit_loopback_development_mode(self) -> None:
        for setting, peer in (("0", "127.0.0.1"), ("1", "192.0.2.9"), ("0", "192.0.2.9")):
            with (
                self.subTest(setting=setting, peer=peer),
                patch.dict(os.environ, {"DOC_ASSISTANT_ALLOW_LOOPBACK_HTTP": setting}),
                patch.object(main.demo_sessions, "ingest") as ingest,
                TestClient(main.app, base_url="http://localhost", client=(peer, 45000)) as local,
            ):
                upload = local.post("/upload", files={"file": ("demo.txt", b"Synthetic content.", "text/plain")})
                self.assertEqual(upload.status_code, 400)
                self.assertIn("HTTPS", upload.json()["detail"])
                self.assertNotIn("set-cookie", upload.headers)
                ingest.assert_not_called()


if __name__ == "__main__":
    unittest.main()
