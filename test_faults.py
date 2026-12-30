"""The disk fills up, the parser is slow, the index fails: the answer is right and nothing is left behind."""

import asyncio
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

with (
    patch("dotenv.load_dotenv"),
    patch.dict(os.environ, {"OPENAI_API_KEY": "", "ANONYMIZED_TELEMETRY": "False"}),
):
    import main

UPLOAD = {"file": ("note.txt", b"A private sentence about the refund policy.", "text/plain")}


class FaultTests(unittest.TestCase):
    def setUp(self) -> None:
        main.reset_runtime_state()
        self.client = TestClient(main.app, base_url="https://testserver", raise_server_exceptions=False)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patcher = patch.object(tempfile, "tempdir", self.directory.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_full_disk_leaves_no_part_of_the_document_behind(self) -> None:
        real = tempfile.NamedTemporaryFile

        def full_disk(*args, **kwargs):
            handle = real(*args, **kwargs)
            write = handle.write

            def fail(content: bytes) -> None:
                write(content[:10])
                raise OSError(28, "No space left on device")

            handle.write = fail  # type: ignore[method-assign,assignment]
            return handle

        with patch.object(tempfile, "NamedTemporaryFile", full_disk):
            response = self.client.post("/upload", files=UPLOAD)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["detail"], "Document processing failed")
        self.assertEqual(os.listdir(self.directory.name), [])
        self.assertEqual(self.client.post("/upload", files=UPLOAD).status_code, 200)

    def test_an_index_failure_says_so_without_the_document_and_can_be_retried(self) -> None:
        with patch.object(main.demo_sessions, "ingest", side_effect=MemoryError("private sentence")):
            response = self.client.post("/upload", files=UPLOAD)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("private", response.text)
        self.assertEqual(os.listdir(self.directory.name), [])
        self.assertEqual(self.client.post("/upload", files=UPLOAD).status_code, 200)

    def test_the_service_keeps_answering_while_a_slow_document_is_read(self) -> None:
        release = threading.Event()
        process = main.doc_processor.process

        def slow(path: str, filename: str) -> dict:
            # Stands for a large or hostile file. Gives up by itself so a blocked server fails, not hangs.
            release.wait(5)
            return process(path, filename)

        async def run() -> tuple[int, bool, int]:
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                upload = asyncio.create_task(client.post("/upload", files=UPLOAD))
                await asyncio.sleep(0.2)
                health = await client.get("/healthz")
                still_reading = not upload.done()
                release.set()
                return health.status_code, still_reading, (await upload).status_code

        with patch.object(main.doc_processor, "process", slow):
            self.assertEqual(asyncio.run(run()), (200, True, 200))


if __name__ == "__main__":
    unittest.main()
