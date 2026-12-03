"""Live-provider admission accepts only the repository's synthetic evaluation inputs."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from provider_policy import LIVE_FIXTURES

with patch("dotenv.load_dotenv"), patch.dict(os.environ, {"ANONYMIZED_TELEMETRY": "False", "OPENAI_API_KEY": ""}):
    import main
    from rag_engine import RAGEngine

QUESTION = "วันลาพักร้อนกี่วัน"
DOCUMENT = Path(__file__).with_name("sample-documents") / "company-policy.txt"
TOKEN = "p" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class LiveProviderPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "budget.sqlite3"
        settings = patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "synthetic-fixture-only",
                "DOC_ASSISTANT_ACCESS_TOKEN": TOKEN,
                "DOC_ASSISTANT_BUDGET_DB": str(self.path),
                "DOC_ASSISTANT_ALLOW_LIVE_PROVIDER": "1",
            },
        )
        settings.start()
        self.addCleanup(settings.stop)
        self.client = TestClient(main.app, base_url="https://testserver")

    def _upload(self, name: str, content: bytes):
        return self.client.post("/upload", files={"file": (name, content, "text/plain")}, headers=AUTH)

    def _query(self, question: str = QUESTION):
        return self.client.post("/query", json={"question": question}, headers=AUTH)

    def test_each_pinned_fixture_matches_its_bundled_file(self) -> None:
        for name, fixture in LIVE_FIXTURES.items():
            with self.subTest(name=name):
                self.assertTrue(fixture.matches((DOCUMENT.parent / name).read_bytes()))

    def test_configured_key_and_token_do_not_enable_the_provider_by_default(self) -> None:
        for setting in ("", "0", "true"):
            with (
                self.subTest(setting=setting),
                patch.dict(os.environ, {"DOC_ASSISTANT_ALLOW_LIVE_PROVIDER": setting}),
                patch.object(main.rag_engine, "query") as query,
                patch.object(main.rag_engine, "ingest_chunks") as ingest,
            ):
                self.assertEqual(self._upload(DOCUMENT.name, DOCUMENT.read_bytes()).status_code, 503)
                self.assertEqual(self._query().status_code, 503)
                self.assertFalse(self.path.exists())
                query.assert_not_called()
                ingest.assert_not_called()
                self.assertEqual(self.client.get("/healthz").status_code, 200)

    def test_unapproved_upload_never_reaches_parsing_or_provider(self) -> None:
        approved = DOCUMENT.read_bytes()
        same_length = b"x" + approved[1:]
        self.assertNotEqual(same_length, approved)
        with (
            patch.object(main.doc_processor, "process") as parse,
            patch.object(main.rag_engine, "ingest_chunks") as ingest,
        ):
            for name, payload in (
                ("other.txt", approved),
                (DOCUMENT.name, same_length),
                (DOCUMENT.name, approved + b"\n"),
            ):
                with self.subTest(name=name, size=len(payload)):
                    self.assertEqual(self._upload(name, payload).status_code, 403)
            parse.assert_not_called()
            ingest.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_question_outside_the_fixed_set_is_rejected_without_a_reservation(self) -> None:
        with patch.object(main.rag_engine, "query") as query:
            self.assertEqual(self._query(f"{QUESTION} (fixture note)").status_code, 403)
            query.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_approved_fixture_and_question_reach_only_the_synthetic_provider(self) -> None:
        engine = RAGEngine()
        self.addCleanup(engine.chroma_client.delete_collection, engine._chroma_name)
        embeddings = Mock()
        embeddings.create.side_effect = lambda **kwargs: SimpleNamespace(
            data=[SimpleNamespace(embedding=[1.0, 0.0]) for _ in kwargs["input"]],
            usage=SimpleNamespace(total_tokens=len(kwargs["input"])),
        )
        completions = Mock()
        completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Synthetic answer."))], usage=None
        )
        provider = SimpleNamespace(embeddings=embeddings, chat=SimpleNamespace(completions=completions))
        with patch.object(engine, "_client", provider), patch.object(main, "rag_engine", engine):
            self.assertEqual(self._upload(DOCUMENT.name, DOCUMENT.read_bytes()).status_code, 200)
            answer = self._query()
        self.assertEqual(answer.status_code, 200)
        self.assertTrue(answer.json()["grounded"])
        self.assertEqual(answer.json()["sources"][0]["source"], DOCUMENT.name)
        expected = main.doc_processor.process(str(DOCUMENT), DOCUMENT.name)["chunks"]
        self.assertEqual(embeddings.create.call_count, 2)
        self.assertEqual(embeddings.create.call_args_list[0].kwargs["input"], [item["text"] for item in expected])
        self.assertEqual(embeddings.create.call_args_list[1].kwargs["input"], [QUESTION])
        completions.create.assert_called_once()

    def test_provider_client_access_stops_even_when_a_client_is_cached(self) -> None:
        with (
            patch.dict(os.environ, {"DOC_ASSISTANT_ALLOW_LIVE_PROVIDER": "0"}),
            patch.object(main.rag_engine, "_client", Mock()),
            self.assertRaisesRegex(RuntimeError, "disabled"),
        ):
            _ = main.rag_engine.client
