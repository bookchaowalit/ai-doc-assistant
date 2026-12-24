"""Demo mode: the same upload/retrieve/cite flow with no AI provider.

Embeddings are a local hashed bag of words plus character trigrams (so Thai text, which has
no spaces, still matches), and the "answer" is the best-matching passage quoted verbatim.
Demo retrieval uses a separate collection per browser session and makes no provider calls.
"""

from __future__ import annotations

import hashlib
import math
import re
import secrets
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from chromadb.errors import NotFoundError

from rag_engine import RAGEngine

if TYPE_CHECKING:
    from openai import OpenAI

DEMO_DIMENSIONS = 512
DEMO_MAX_CHUNKS = 2000
DEMO_MAX_SESSIONS = 32
DEMO_SESSION_SECONDS = 3600
DEMO_PREFIX = "[Demo mode: no AI model was called. Best-matching passage from the uploaded documents]"
_WORD = re.compile(r"\w+", re.UNICODE)


def _features(text: str) -> list[str]:
    features: list[str] = []
    for word in _WORD.findall(text.lower()):
        features.append(f"w:{word}")
        padded = f" {word} "
        features.extend(f"c:{padded[i : i + 3]}" for i in range(len(padded) - 2))
    return features


def hashed_embedding(text: str, dimensions: int = DEMO_DIMENSIONS) -> list[float]:
    """Deterministic, L2-normalised feature-hashing vector (not a semantic model)."""
    vector = [0.0] * dimensions
    for feature in _features(text):
        digest = hashlib.blake2b(feature.encode(), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "big") % dimensions
        sign = 1.0 if digest[4] & 1 else -1.0
        vector[bucket] += sign
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0:
        vector[0] = 1.0
        return vector
    return [v / norm for v in vector]


class DemoKnowledgeBaseFull(Exception):
    """The in-memory demo index reached DEMO_MAX_CHUNKS."""


class DemoRAGEngine(RAGEngine):
    collection_name = "demo_knowledge_base"
    # Lexical vectors are far apart for paraphrases; this cut-off was tuned on the bundled samples.
    no_evidence_distance = 0.85

    def __init__(self) -> None:
        super().__init__()
        self._api_key = ""

    @property
    def client(self) -> OpenAI:
        raise RuntimeError("Demo mode never calls an AI provider.")

    def _embed(self, texts: list[str]) -> tuple[list[list[float]], int]:
        return [hashed_embedding(t) for t in texts], 0

    def net_new(self, chunks: list[dict]) -> int:
        """How many chunks this upload adds once the version it replaces is gone."""
        return len(chunks) - len(self._replaced_ids(chunks))

    def ingest_chunks(self, chunks: list[dict]) -> None:
        if self.total_chunks + self.net_new(chunks) > DEMO_MAX_CHUNKS:
            raise DemoKnowledgeBaseFull
        super().ingest_chunks(chunks)

    def _build_context(self, documents: list, metadatas: list) -> str:
        return "\n\n".join(documents)  # quoted verbatim, so no label

    def _generate_answer(self, question: str, context: str) -> tuple[str, float]:
        best = context.split("\n\n", 1)[0].strip()
        if len(best) > 600:
            best = best[:600].rstrip() + "..."
        return f"{DEMO_PREFIX}\n\n{best}", 0.0

    def close(self) -> None:
        with suppress(NotFoundError):
            self.chroma_client.delete_collection(self._chroma_name)


@dataclass(frozen=True)
class DemoSession:
    engine: DemoRAGEngine
    expires_at: float


class DemoSessionStore:
    """Own the demo collections and enforce expiry and process-wide resource limits."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_sessions: int = DEMO_MAX_SESSIONS,
        max_chunks: int = DEMO_MAX_CHUNKS,
    ) -> None:
        self._clock = clock
        self._max_sessions = max_sessions
        self._max_chunks = max_chunks
        self._sessions: dict[str, DemoSession] = {}
        self._empty = DemoRAGEngine()
        self._lock = threading.Lock()

    def _expire(self, now: float) -> None:
        expired = [key for key, session in self._sessions.items() if session.expires_at <= now]
        for key in expired:
            self._sessions[key].engine.close()
            del self._sessions[key]

    def _engine(self, token: str | None) -> DemoRAGEngine:
        self._expire(self._clock())
        session = self._sessions.get(token or "")
        return session.engine if session is not None else self._empty

    def ingest(self, token: str | None, chunks: list[dict]) -> str | None:
        """Append to an active collection, or return a fresh token for a new collection."""
        with self._lock:
            now = self._clock()
            self._expire(now)
            if not chunks:
                return None
            total = sum(session.engine.total_chunks for session in self._sessions.values())
            session = self._sessions.get(token or "")
            added = session.engine.net_new(chunks) if session is not None else len(chunks)
            if total + added > self._max_chunks:
                raise DemoKnowledgeBaseFull

            if session is not None:
                session.engine.ingest_chunks(chunks)
                return None
            if len(self._sessions) >= self._max_sessions:
                raise DemoKnowledgeBaseFull

            next_token = secrets.token_urlsafe(32)
            engine = DemoRAGEngine()
            try:
                engine.ingest_chunks(chunks)
            except Exception:
                engine.close()
                raise
            self._sessions[next_token] = DemoSession(engine, now + DEMO_SESSION_SECONDS)
            return next_token

    def query(self, token: str | None, question: str, top_k: int) -> dict:
        with self._lock:
            return self._engine(token).query(question, top_k=top_k)

    def get_stats(self, token: str | None) -> dict[str, object]:
        with self._lock:
            return self._engine(token).get_stats()

    def reset(self) -> None:
        with self._lock:
            for session in self._sessions.values():
                session.engine.close()
            self._sessions.clear()
