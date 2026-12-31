"""Property tests: any file is read or refused in words, no text is lost in chunking, and the
spend limits match a plain model. Derandomized, so CI and a desk run the same examples."""

import os
import re
import sqlite3
import tempfile
from contextlib import closing
from functools import partial
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

with (
    patch("dotenv.load_dotenv"),
    patch.dict(os.environ, {"OPENAI_API_KEY": "", "ANONYMIZED_TELEMETRY": "False"}),
):
    import main
    from document_processor import DocumentProcessor
    from limits import DAY_SECONDS, MemoryCounterStore, check_limits
    from test_real_documents import make_docx, make_pdf

PROPERTY = settings(derandomize=True, deadline=None, suppress_health_check=[HealthCheck.too_slow])
SAMPLES = {
    ".pdf": make_pdf("The warranty lasts 24 months."),
    ".docx": make_docx("The warranty lasts 24 months."),
    ".txt": "ลาพักร้อนได้ 6 วันต่อปี. Annual leave is six days.".encode(),
}

# Damage: cut the end off, overwrite a few bytes, repeat a slice.
edits = st.lists(st.tuples(st.floats(0, 1), st.binary(min_size=1, max_size=8)), max_size=6)


def damaged(sample: bytes, keep: float, changes: list[tuple[float, bytes]]) -> bytes:
    data = bytearray(sample[: int(len(sample) * keep)])
    for where, junk in changes:
        at = int(len(data) * where)
        data[at : at + len(junk)] = junk
    return bytes(data)


uploads = st.sampled_from(sorted(SAMPLES)).flatmap(
    lambda ext: st.tuples(
        st.just(ext),
        st.one_of(
            st.binary(max_size=300),
            st.builds(damaged, st.just(SAMPLES[ext]), st.floats(0, 1), edits),
        ),
    )
)


@settings(PROPERTY, max_examples=250)
@given(uploads)
@example((".txt", b"\xff\xfe\x00a"))
@example((".pdf", SAMPLES[".docx"]))
def test_any_file_is_read_or_refused_and_no_copy_is_left(upload):
    extension, content = upload
    main.reset_runtime_state()
    client = TestClient(main.app, base_url="https://testserver", raise_server_exceptions=False)
    with tempfile.TemporaryDirectory() as directory, patch.object(tempfile, "tempdir", directory):
        response = client.post("/upload", files={"file": (f"file{extension}", content, "application/octet-stream")})
        left = os.listdir(directory)
    assert response.status_code in (200, 422), response.text
    assert isinstance(response.json()["detail" if response.status_code == 422 else "message"], str)
    assert left == []


@settings(PROPERTY, max_examples=200)
@given(
    # A short random piece repeated, so most texts are longer than several chunks.
    st.builds(
        lambda parts, times: "".join(parts) * times,
        st.lists(st.sampled_from([*"abกขค .?!\n\t", ". ", "? "]), min_size=30, max_size=200),
        st.integers(1, 40),
    ).filter(str.strip),
)
def test_chunking_keeps_every_character_and_stays_within_the_size(text):
    chunks = DocumentProcessor()._chunk_text(text, "f.txt")
    cleaned = re.sub(r"\s+", " ", text).strip()
    covered = 0
    last_start = -1
    for number, chunk in enumerate(chunks):
        start, end = chunk["metadata"]["start_char"], chunk["metadata"]["end_char"]
        assert chunk["id"] == f"f.txt_chunk_{number}"
        assert chunk["text"] == cleaned[start:end].strip()
        assert 0 < len(chunk["text"]) <= 500
        assert start > last_start
        # A gap between two chunks may hold only spaces.
        assert cleaned[covered:start].strip() == ""
        covered, last_start = max(covered, end), start
    assert cleaned[covered:] == ""


requests = st.lists(
    st.tuples(st.sampled_from(["a", "b", "c"]), st.sampled_from([0, 1, 20, 59, 60, 61, 3600, DAY_SECONDS])),
    max_size=40,
)


@settings(PROPERTY, max_examples=150)
@given(steps=requests, per_minute=st.integers(1, 4), cap=st.integers(1, 6))
def test_spend_limits_allow_exactly_what_the_model_allows(steps, per_minute, cap):
    with tempfile.TemporaryDirectory() as directory:
        env = {
            "DOC_ASSISTANT_ACCESS_TOKEN": "s" * 32,
            "DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE": str(per_minute),
            "DOC_ASSISTANT_DAILY_REQUEST_CAP": str(cap),
            "DOC_ASSISTANT_BUDGET_DB": str(Path(directory) / "budget.sqlite3"),
        }
        store = MemoryCounterStore()
        now = 20_000 * DAY_SECONDS
        allowed: list[tuple[str, int]] = []
        for client, wait in steps:
            now += wait
            today = sum(1 for _, at in allowed if at // DAY_SECONDS == now // DAY_SECONDS)
            minute = sum(1 for who, at in allowed if who == client and at // 60 == now // 60)
            expected = today < cap and minute < per_minute
            decision = check_limits(store, client, "live", env, clock=partial(float, now))
            assert decision.ok == expected, (decision, today, minute)
            if expected:
                allowed.append((client, now))
            else:
                assert decision.status == 429 and (decision.retry_after or 0) >= 1


def test_a_budget_written_by_the_running_release_still_counts_after_an_upgrade():
    # The table as the released code wrote it (limits.py, first durable release).
    day_end = 20_001 * DAY_SECONDS
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "budget.sqlite3"
        with closing(sqlite3.connect(path)) as database, database:
            database.execute(
                "CREATE TABLE live_budget (bucket TEXT PRIMARY KEY, reset_at INTEGER NOT NULL,"
                " used INTEGER NOT NULL CHECK (used >= 0))"
            )
            database.execute("INSERT INTO live_budget VALUES ('daily', ?, 4)", (day_end,))
        env = {
            "DOC_ASSISTANT_ACCESS_TOKEN": "s" * 32,
            "DOC_ASSISTANT_DAILY_REQUEST_CAP": "5",
            "DOC_ASSISTANT_BUDGET_DB": str(path),
        }
        now = day_end - 3600
        first, second = (check_limits(MemoryCounterStore(), "a", "live", env, clock=lambda: now) for _ in range(2))
        assert (first.ok, second.ok, second.status) == (True, False, 429)


@settings(PROPERTY, max_examples=60)
@given(st.lists(st.tuples(st.sampled_from(["a.txt", "b.txt", "c.txt"]), st.integers(1, 5)), max_size=12))
def test_a_file_uploaded_again_replaces_its_chunks_and_the_cap_holds(uploads):
    from demo_engine import DemoKnowledgeBaseFull, DemoSessionStore

    store = DemoSessionStore(max_chunks=8)
    token = None
    held: dict[str, int] = {}
    try:
        for name, count in uploads:
            chunks = [
                {"id": f"{name}_chunk_{i}", "text": f"{name} part {i}", "metadata": {"source": name, "chunk_id": i}}
                for i in range(count)
            ]
            fits = sum({**held, name: count}.values()) <= 8
            try:
                token = store.ingest(token, chunks) or token
                assert fits
                held[name] = count
            except DemoKnowledgeBaseFull:
                assert not fits
            stats = store.get_stats(token)
            assert (stats["total_chunks"], stats["total_documents"]) == (sum(held.values()), len(held))
    finally:
        store.reset()
