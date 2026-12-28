"""The live answer call uses parameters the current model accepts, and prices them. No provider call."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import rag_engine
from rag_engine import RAGEngine


class ChatModelTests(unittest.TestCase):
    def test_answer_call_parameters_and_cost(self) -> None:
        client = MagicMock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))],
            usage=SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=1_000_000),
        )
        with patch.object(RAGEngine, "client", new_callable=PropertyMock, return_value=client):
            answer, cost = RAGEngine()._generate_answer("question", "context")
        self.assertEqual(answer, "answer")
        self.assertAlmostEqual(cost, rag_engine.CHAT_INPUT_PRICE_PER_1M + rag_engine.CHAT_OUTPUT_PRICE_PER_1M)
        sent = client.chat.completions.create.call_args.kwargs
        self.assertEqual(sent["model"], rag_engine.CHAT_MODEL)
        self.assertEqual(sent["reasoning_effort"], "none")
        self.assertEqual(sent["max_completion_tokens"], 500)
        self.assertNotIn("max_tokens", sent)


if __name__ == "__main__":
    unittest.main()
