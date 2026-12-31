"""The callers of ``load.py`` (run by Locust, not by itself)."""

from __future__ import annotations

import uuid

from locust import HttpUser, constant, task  # type: ignore[import-not-found]

LARGE = ("The warehouse opens at nine and closes at six. " * 6000).encode()


class Caller(HttpUser):
    wait_time = constant(0.2)

    def on_start(self) -> None:
        self.word = f"code{uuid.uuid4().hex[:10]}"
        self.name_ = f"{self.word}.txt"
        self.upload()

    @task(1)
    def upload(self) -> None:
        text = f"The private password word of this caller is {self.word}. " * 20
        self.client.post("/upload", files={"file": (self.name_, text.encode(), "text/plain")}, name="upload")

    @task(8)
    def query(self) -> None:
        question = {"question": f"What is the private password word {self.word}?"}
        with self.client.post("/query", json=question, name="query", catch_response=True) as answer:
            if answer.status_code != 200:
                answer.failure(f"query answered {answer.status_code}")
                return
            sources = {source["source"] for source in answer.json()["sources"]}
            if sources != {self.name_}:
                answer.failure(f"sources were {len(sources)} files, not only the caller's own")

    @task(4)
    def health(self) -> None:
        self.client.get("/healthz", name="health")


class LargeUploader(HttpUser):
    """One caller who keeps replacing a document of several hundred chunks."""

    fixed_count = 1
    wait_time = constant(2)

    @task
    def upload_large(self) -> None:
        self.client.post("/upload", files={"file": ("large.txt", LARGE, "text/plain")}, name="upload large")
