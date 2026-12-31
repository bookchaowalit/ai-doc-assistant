"""
RAG-as-a-Service Demo — FastAPI Backend
Turn company documents into an AI assistant that answers questions 24/7
"""

import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from anyio import CapacityLimiter, current_time, move_on_after, to_thread
from dotenv import load_dotenv
from fastapi import FastAPI, File, Header, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from access import AccessMode, access_mode
from demo_engine import DEMO_SESSION_SECONDS, DemoKnowledgeBaseFull, DemoSessionStore
from document_processor import DocumentProcessor, UnreadableDocument
from limits import MemoryCounterStore, check_limits
from observability import init_sentry
from provider_policy import LIVE_FIXTURES, LIVE_QUESTIONS, live_provider_enabled
from rag_engine import RAGEngine

load_dotenv()
init_sentry()

logger = logging.getLogger(__name__)
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt"}
cors_origins = [
    origin.strip() for origin in os.getenv("CORS_ALLOW_ORIGINS", "http://localhost:8000").split(",") if origin.strip()
]

app = FastAPI(
    title="RAG-as-a-Service",
    description="Turn company documents into an AI assistant",
    version="1.0.0",
)

# An upload is held in memory and on disk while it waits to be read, so only a few are taken in at once.
MAX_OPEN_UPLOADS = 8
# A sender that stalls gives its place back after this long; 10 MB fits at about 1.5 Mbit/s.
UPLOAD_SECONDS = 60
upload_slots = CapacityLimiter(MAX_OPEN_UPLOADS)


class UploadGate:
    """Leaves an upload's body unread until there is room for it, so the sender waits instead of the server."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/upload":
            await self.app(scope, receive, send)
            return
        async with upload_slots:
            deadline = current_time() + UPLOAD_SECONDS
            whole = False

            async def receive_in_time() -> Message:
                nonlocal whole
                if whole:  # the file is here; what is left to hear is that the sender hung up
                    return await receive()
                with move_on_after(deadline - current_time()):
                    message = await receive()
                    whole = not message.get("more_body", False)
                    return message
                raise HTTPException(status_code=408, detail="The upload took too long. Please try again.")

            await self.app(scope, receive_in_time, send)


app.add_middleware(UploadGate)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# The OpenAI index is shared by token holders. Each demo browser has a separate local collection.
doc_processor = DocumentProcessor()
rag_engine = RAGEngine()
demo_sessions = DemoSessionStore()
limit_store = MemoryCounterStore()
# One document at a time, so parsing never needs more memory than one document does.
parse_limiter = CapacityLimiter(1)
# The demo index serves one call at a time (it holds a lock). One thread for it, so that calls waiting
# their turn wait on the event loop instead of filling the shared threads.
index_limiter = CapacityLimiter(1)


def reset_runtime_state() -> None:
    """Clear in-process demo state for tests."""
    global limit_store
    limit_store = MemoryCounterStore()
    demo_sessions.reset()


def _client_id(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _demo_cookie(request: Request) -> tuple[str, bool]:
    loopback = {"127.0.0.1", "::1"}
    if (
        os.getenv("DOC_ASSISTANT_ALLOW_LOOPBACK_HTTP") == "1"
        and request.url.scheme == "http"
        and request.url.hostname in loopback | {"localhost"}
        and request.client is not None
        and request.client.host in loopback
    ):
        return "doc_assistant_demo_local", False
    return "__Host-doc_assistant_demo", True


def _request_mode(authorization: str | None) -> AccessMode:
    mode = access_mode(authorization)
    if mode == "live" and not live_provider_enabled():
        raise HTTPException(status_code=503, detail="Live provider evaluation is disabled")
    return mode


async def _admit(request: Request, mode: AccessMode) -> None:
    """Reserve quota for a request that passed the evaluation data policy."""
    client = _client_id(request)
    if mode == "live":
        decision = await run_in_threadpool(check_limits, limit_store, client, mode, os.environ, clock=time.time)
    else:
        decision = check_limits(limit_store, client, mode, os.environ, clock=time.time)
    if not decision.ok:
        headers = {"Retry-After": str(decision.retry_after)} if decision.retry_after else None
        raise HTTPException(status_code=decision.status, detail=decision.detail, headers=headers)


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=3, ge=1, le=10)


class QueryResponse(BaseModel):
    answer: str
    sources: list[dict]
    confidence: float
    latency_ms: float
    cost_usd: float
    grounded: bool
    mode: str


# Serve static files (chat UI)
static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse | FileResponse:
    # Browsers get the Thai-language 404 page; API clients keep the JSON error body.
    if exc.status_code == 404 and "text/html" in request.headers.get("accept", ""):
        return FileResponse(os.path.join(static_dir, "404.html"), status_code=404)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.get("/")
async def root():
    return FileResponse(os.path.join(static_dir, "index.html"))


@app.get("/health")
async def health():
    """Liveness: process is up and event loop is responsive."""
    return {"status": "ok"}


@app.get("/healthz")
async def healthz():
    """Kubernetes-style liveness alias."""
    return {"status": "ok"}


@app.get("/readyz")
async def readyz():
    """
    Readiness: process accepts traffic.
    Does not require OpenAI connectivity (query endpoints fail closed without a key).
    """
    return {"status": "ready"}


@app.post("/upload")
async def upload_document(
    request: Request,
    response: Response,
    file: UploadFile = File(...),  # noqa: B008 - FastAPI dependency marker, evaluated by FastAPI per request
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Upload and process a document"""
    mode = _request_mode(authorization)
    cookie, secure = _demo_cookie(request)
    if mode == "demo" and secure and request.url.scheme != "https":
        raise HTTPException(status_code=400, detail="Use HTTPS to upload demo documents")
    if mode == "demo":
        await _admit(request, mode)
    response.headers["Cache-Control"] = "private, no-store"
    filename = file.filename or ""
    extension = Path(filename).suffix.lower()
    if not filename or Path(filename).name != filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Filename must be a single safe name")
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=415, detail="Unsupported document type")

    fixture = LIVE_FIXTURES.get(filename) if mode == "live" else None
    if mode == "live" and fixture is None:
        raise HTTPException(status_code=403, detail="Use a bundled synthetic document for live evaluation")

    temp_path = None
    try:
        max_bytes = fixture.size if fixture is not None else MAX_UPLOAD_BYTES
        content = await file.read(max_bytes + 1)
        if fixture is not None:
            if not fixture.matches(content):
                raise HTTPException(status_code=403, detail="Use a bundled synthetic document for live evaluation")
            await _admit(request, mode)
        elif len(content) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Document exceeds the upload size limit")

        with tempfile.NamedTemporaryFile(mode="wb", prefix="ai-doc-", suffix=extension, delete=False) as temp_file:
            temp_path = temp_file.name  # first, so a failed write (full disk) is cleaned up too
            temp_file.write(content)

        # Process document
        # Off the event loop: a large document must not stop health checks and other callers.
        result = await to_thread.run_sync(doc_processor.process, temp_path, filename, limiter=parse_limiter)
        if not result["chunks"]:
            raise ValueError("No text found in the document")  # accepting it would leave an earlier version in use

        # Generate embeddings and store
        try:
            if mode == "live":
                rag_engine.ingest_chunks(result["chunks"])
            else:
                token = await to_thread.run_sync(
                    demo_sessions.ingest, request.cookies.get(cookie), result["chunks"], limiter=index_limiter
                )
                if token is not None:
                    response.set_cookie(
                        cookie,
                        token,
                        max_age=DEMO_SESSION_SECONDS,
                        path="/",
                        secure=secure,
                        httponly=True,
                        samesite="strict",
                    )
        except DemoKnowledgeBaseFull as exc:
            raise HTTPException(status_code=507, detail="The demo knowledge base is full. Try again later.") from exc
        except RuntimeError as exc:
            if "OPENAI_API_KEY is not set" in str(exc):
                raise HTTPException(
                    status_code=503,
                    detail="AI provider is not configured for document ingestion",
                ) from exc
            raise

        return {
            "status": "success",
            "mode": mode,
            "filename": filename,
            "chunks_created": len(result["chunks"]),
            "message": f"Document processed into {len(result['chunks'])} chunks",
        }
    except HTTPException:
        raise
    except UnreadableDocument as exc:
        logger.warning("Rejected document (%s)", type(exc).__name__)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (UnicodeDecodeError, ValueError) as exc:
        logger.warning("Rejected document (%s)", type(exc).__name__)
        raise HTTPException(status_code=422, detail="Document could not be processed") from exc
    except Exception as exc:
        logger.error("Document processing failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Document processing failed") from exc
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass


@app.post("/query", response_model=QueryResponse)
async def query_knowledge_base(
    body: QueryRequest,
    request: Request,
    response: Response,
    authorization: str | None = Header(default=None),
) -> QueryResponse:
    """Ask a question and get an answer with citations"""
    mode = _request_mode(authorization)
    if mode == "live" and body.question not in LIVE_QUESTIONS:
        raise HTTPException(status_code=403, detail="Use a listed synthetic question for live evaluation")
    await _admit(request, mode)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        if mode == "live":
            result = rag_engine.query(body.question, top_k=body.top_k)
        else:
            cookie, _ = _demo_cookie(request)
            result = await to_thread.run_sync(
                demo_sessions.query, request.cookies.get(cookie), body.question, body.top_k, limiter=index_limiter
            )
        return QueryResponse(**result, mode=mode)
    except RuntimeError as exc:
        if "OPENAI_API_KEY is not set" in str(exc):
            raise HTTPException(
                status_code=503,
                detail="AI provider is not configured for querying",
            ) from exc
        logger.error("Query runtime failure (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Query could not be completed") from exc
    except Exception as exc:
        logger.error("Query failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Query could not be completed") from exc


@app.get("/stats")
async def get_stats(
    request: Request, response: Response, authorization: str | None = Header(default=None)
) -> dict[str, object]:
    """Knowledge base statistics for the caller's mode (no provider call, not rate-limited)."""
    mode = access_mode(authorization)
    response.headers["Cache-Control"] = "private, no-store"
    if mode == "live":
        stats = rag_engine.get_stats()
    else:
        cookie, _ = _demo_cookie(request)
        stats = await to_thread.run_sync(demo_sessions.get_stats, request.cookies.get(cookie), limiter=index_limiter)
    return {**stats, "mode": mode}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
