"""Demo engine: local retrieval with citations, and provably no provider call."""

import os
import unittest
from unittest.mock import patch

with patch.dict(os.environ, {"ANONYMIZED_TELEMETRY": "False"}):
    import demo_engine
    from demo_engine import (
        DEMO_PREFIX,
        DEMO_SESSION_SECONDS,
        DemoKnowledgeBaseFull,
        DemoRAGEngine,
        DemoSessionStore,
        hashed_embedding,
    )
    from document_processor import DocumentProcessor
    from rag_engine import NOT_FOUND_MESSAGE

SAMPLES = os.path.join(os.path.dirname(__file__), "sample-documents")


class DemoEngineTests(unittest.TestCase):
    engine: DemoRAGEngine

    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = DemoRAGEngine()
        processor = DocumentProcessor()
        for name in ("company-policy.txt", "thai-legal-contract.txt"):
            cls.engine.ingest_chunks(processor.process(os.path.join(SAMPLES, name), name)["chunks"])

    def test_embedding_is_deterministic_and_normalised(self) -> None:
        a = hashed_embedding("วันลาพักร้อน annual leave")
        self.assertEqual(a, hashed_embedding("วันลาพักร้อน annual leave"))
        self.assertAlmostEqual(sum(v * v for v in a), 1.0, places=6)
        self.assertAlmostEqual(sum(v * v for v in hashed_embedding("")), 1.0, places=6)

    def test_thai_question_is_answered_from_the_right_document_at_zero_cost(self) -> None:
        with patch("rag_engine.OpenAI", side_effect=AssertionError("provider must not be called")):
            result = self.engine.query("วันลาพักร้อนกี่วัน")
        self.assertTrue(result["grounded"])
        self.assertTrue(result["answer"].startswith(DEMO_PREFIX))
        self.assertEqual(result["sources"][0]["source"], "company-policy.txt")
        self.assertEqual(result["cost_usd"], 0)

    def test_unrelated_question_is_not_found(self) -> None:
        result = self.engine.query("How do I bake sourdough bread at home?")
        self.assertFalse(result["grounded"])
        self.assertEqual(result["answer"], NOT_FOUND_MESSAGE)
        self.assertEqual(result["sources"], [])

    def test_demo_client_refuses_provider_access(self) -> None:
        with self.assertRaises(RuntimeError):
            _ = self.engine.client

    def test_demo_index_is_bounded(self) -> None:
        engine = DemoRAGEngine()
        chunk = {"id": "x-0", "text": "t", "metadata": {"source": "x", "chunk_id": 0}}
        with patch.object(demo_engine, "DEMO_MAX_CHUNKS", 0), self.assertRaises(DemoKnowledgeBaseFull):
            engine.ingest_chunks([chunk])
        self.assertEqual(engine.total_chunks, 0)


class ThaiDemoDocumentTests(unittest.TestCase):
    """The questions in the README section "Try the Thai synthetic documents"."""

    engine: DemoRAGEngine
    readme: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = DemoRAGEngine()
        processor = DocumentProcessor()
        for name in ("equipment-loan.txt", "travel-expense.txt"):
            cls.engine.ingest_chunks(processor.process(os.path.join(SAMPLES, "thai-demo", name), name)["chunks"])
        with open(os.path.join(os.path.dirname(__file__), "README.md"), encoding="utf-8") as f:
            cls.readme = f.read()

    def test_covered_questions_quote_the_expected_text_and_source(self) -> None:
        for question, expected, source, chunk_id in (
            ("ยืมโน้ตบุ๊กได้กี่วัน", "ยืมโน้ตบุ๊กได้ครั้งละไม่เกิน 14 วัน", "equipment-loan.txt", 0),
            ("คืนอุปกรณ์ช้าจะเป็นอย่างไร", "จะงดสิทธิ์ยืมอุปกรณ์ 30 วัน", "equipment-loan.txt", 1),
            ("เบิกค่าที่พักต่างจังหวัดได้คืนละเท่าไหร่", "ไม่เกิน 1,400 บาทต่อคืน", "travel-expense.txt", 0),
            ("ต้องส่งใบเสร็จภายในกี่วัน", "ภายใน 15 วันหลังกลับจากเดินทาง", "travel-expense.txt", 1),
        ):
            with self.subTest(question):
                self.assertIn(f"| `{question}` | `{expected}` | `{source} (chunk {chunk_id})` |", self.readme)
                result = self.engine.query(question)
                self.assertTrue(result["grounded"])
                self.assertIn(expected, result["answer"])
                first = result["sources"][0]
                self.assertEqual((first["source"], first["chunk_id"]), (source, chunk_id))

    def test_uncovered_questions_are_not_found(self) -> None:
        for question in ("โบนัสประจำปีได้กี่เดือน", "รหัสผ่าน Wi-Fi คืออะไร", "เมนูอาหารกลางวันมีอะไรบ้าง"):
            with self.subTest(question):
                self.assertIn(f"- `{question}`", self.readme)
                result = self.engine.query(question)
                self.assertFalse(result["grounded"])
                self.assertEqual(result["answer"], NOT_FOUND_MESSAGE)
                self.assertEqual(result["sources"], [])

    def test_known_limit_shared_words_can_quote_a_passage_that_does_not_answer(self) -> None:
        question = "เบิกค่าตั๋วเครื่องบินได้เท่าไหร่"
        self.assertIn(f"`{question}`", self.readme)
        result = self.engine.query(question)
        self.assertTrue(result["grounded"])
        self.assertEqual(result["sources"][0]["source"], "travel-expense.txt")
        self.assertNotIn("เครื่องบิน", result["answer"])


class DemoSessionStoreTests(unittest.TestCase):
    @staticmethod
    def chunk(name: str) -> dict:
        return {"id": name, "text": f"Fixture document {name}.", "metadata": {"source": name, "chunk_id": 0}}

    def test_demo_expiry_removes_the_collection_and_replaces_the_token(self) -> None:
        now = 0.0
        store = DemoSessionStore(clock=lambda: now)
        self.addCleanup(store.reset)
        token = store.ingest(None, [self.chunk("first")])
        self.assertIsNotNone(token)
        now = DEMO_SESSION_SECONDS - 1
        self.assertIsNone(store.ingest(token, [self.chunk("second")]))
        self.assertEqual(store.get_stats(token)["total_documents"], 2)

        now = DEMO_SESSION_SECONDS
        with patch.object(DemoRAGEngine, "close", autospec=True, side_effect=DemoRAGEngine.close) as close:
            self.assertEqual(store.get_stats(token)["total_documents"], 0)
        close.assert_called_once()
        engine = close.call_args.args[0]
        self.assertNotIn(
            engine._chroma_name, {collection.name for collection in engine.chroma_client.list_collections()}
        )
        replacement = store.ingest(token, [self.chunk("replacement")])
        self.assertIsNotNone(replacement)
        self.assertNotEqual(replacement, token)
        self.assertEqual(store.get_stats(replacement)["total_documents"], 1)
        self.assertEqual(store.get_stats(token)["total_documents"], 0)

    def test_chunk_cap_applies_across_sessions(self) -> None:
        store = DemoSessionStore(max_chunks=2)
        self.addCleanup(store.reset)
        first = store.ingest(None, [self.chunk("first")])
        second = store.ingest(None, [self.chunk("second")])
        with self.assertRaises(DemoKnowledgeBaseFull):
            store.ingest(second, [self.chunk("over-cap")])
        self.assertEqual(store.get_stats(first)["total_chunks"], 1)
        self.assertEqual(store.get_stats(second)["total_chunks"], 1)

    def test_expiry_accepts_an_already_removed_collection(self) -> None:
        now = 0.0
        store = DemoSessionStore(clock=lambda: now, max_sessions=1)
        self.addCleanup(store.reset)
        token = store.ingest(None, [self.chunk("removed")])
        assert token is not None
        store._sessions[token].engine.close()
        now = DEMO_SESSION_SECONDS
        self.assertEqual(store.get_stats(token)["total_documents"], 0)
        self.assertIsNotNone(store.ingest(None, [self.chunk("new")]))

    def test_session_cap_leaves_active_browser_usable(self) -> None:
        store = DemoSessionStore(max_sessions=1)
        self.addCleanup(store.reset)
        self.assertIsNone(store.ingest(None, []))
        first = store.ingest(None, [self.chunk("first")])
        with self.assertRaises(DemoKnowledgeBaseFull):
            store.ingest(None, [self.chunk("over-cap")])
        self.assertIsNone(store.ingest(first, [self.chunk("second")]))
        self.assertEqual(store.get_stats(first)["total_chunks"], 2)

    def test_failed_first_ingest_drops_the_empty_collection(self) -> None:
        store = DemoSessionStore(max_sessions=1)
        self.addCleanup(store.reset)
        with (
            patch.object(DemoRAGEngine, "ingest_chunks", side_effect=RuntimeError("fixture ingest failed")),
            patch.object(DemoRAGEngine, "close", autospec=True, side_effect=DemoRAGEngine.close) as close,
            self.assertRaisesRegex(RuntimeError, "fixture ingest failed"),
        ):
            store.ingest(None, [self.chunk("first")])
        close.assert_called_once()
        first = store.ingest(None, [self.chunk("retry")])
        self.assertEqual(store.get_stats(first)["total_chunks"], 1)


if __name__ == "__main__":
    unittest.main()
