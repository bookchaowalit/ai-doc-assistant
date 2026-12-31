"""The disk fills up, the parser is slow, the index fails: the answer is right and nothing is left behind."""

import asyncio
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx
from anyio import to_thread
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

        released: list[bool] = []

        def slow(path: str, filename: str) -> dict:
            # Stands for a large or hostile file. Gives up by itself so a blocked server fails, not hangs.
            released.append(release.wait(5))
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
        # False: nobody could release the reader, because it was holding up the event loop.
        self.assertEqual(released, [True])

    def test_a_waiting_upload_is_not_read_until_there_is_room_for_it(self) -> None:
        release = threading.Event()
        process = main.doc_processor.process
        pulled: list[bool] = []
        limit = getattr(main, "MAX_OPEN_UPLOADS", 8)

        def slow(path: str, filename: str) -> dict:
            release.wait(5)
            return process(path, filename)

        async def body():
            pulled.append(True)
            yield (
                b'--x\r\nContent-Disposition: form-data; name="file"; filename="late.txt"\r\n'
                b"Content-Type: text/plain\r\n\r\nThe late document.\r\n--x--\r\n"
            )

        async def run():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                held = [asyncio.create_task(client.post("/upload", files=UPLOAD)) for _ in range(limit)]
                await asyncio.sleep(0.3)
                late = asyncio.create_task(
                    client.post("/upload", content=body(), headers={"content-type": "multipart/form-data; boundary=x"})
                )
                await asyncio.sleep(0.3)
                read_while_full = list(pulled)
                release.set()
                codes = [(await task).status_code for task in held]
                return read_while_full, codes, (await late).status_code

        with (
            patch.object(main.doc_processor, "process", slow),
            patch.dict(os.environ, {"DEMO_REQUESTS_PER_MINUTE": "1000"}),
        ):
            read_while_full, codes, late = asyncio.run(run())
        self.assertEqual(read_while_full, [])
        self.assertEqual((set(codes), late), ({200}, 200))

    def test_senders_that_stall_give_their_places_back(self) -> None:
        never = asyncio.Event()

        async def stalled():
            yield b"--x\r\n"
            await never.wait()

        async def run() -> tuple[list[int], int]:
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                kind = {"content-type": "multipart/form-data; boundary=x"}
                stuck = [
                    asyncio.create_task(client.post("/upload", content=stalled(), headers=kind))
                    for _ in range(main.MAX_OPEN_UPLOADS)
                ]
                await asyncio.sleep(0.1)
                late = await asyncio.wait_for(client.post("/upload", files=UPLOAD), 5)
                return [(await task).status_code for task in stuck], late.status_code

        with (
            patch.object(main, "UPLOAD_SECONDS", 0.5),
            patch.dict(os.environ, {"DEMO_REQUESTS_PER_MINUTE": "1000"}),
        ):
            self.assertEqual(asyncio.run(run()), ([408] * main.MAX_OPEN_UPLOADS, 200))

    def test_calls_waiting_for_the_demo_index_hold_no_shared_thread(self) -> None:
        async def run() -> tuple[int, set[int]]:
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                with main.demo_sessions._lock:  # stands for a large document being indexed
                    waiting = [asyncio.create_task(client.get("/stats")) for _ in range(30)]
                    waiting.append(asyncio.create_task(client.post("/query", json={"question": "refund?"})))
                    await asyncio.sleep(0.5)
                    held = to_thread.current_default_thread_limiter().borrowed_tokens
                return int(held), {(await task).status_code for task in waiting}

        self.assertEqual(asyncio.run(run()), (0, {200}))


if __name__ == "__main__":
    unittest.main()
