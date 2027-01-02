# RAG-as-a-Service Demo

> **เดโมในเครื่อง (local demo):** งานทดลองที่รันบนเครื่องของผู้ลองเท่านั้น ยังไม่เคยเผยแพร่เป็นบริการ

A demo FastAPI app: upload PDF/DOCX/TXT documents, then ask questions (Thai or English) and get
answers that cite the source chunks. Lab project: not deployed, no live URL. See `PRODUCT.md`
for what works today and its limits.

## Features

- **Document upload**: PDF, DOCX, TXT up to 10 MiB, chunked with overlap
- **Vector search**: ChromaDB, in process memory (lost on restart)
- **Two modes** (see "Access and spend control"):
  - **live**: provider evaluation with the bundled synthetic corpus and fixed sample questions
  - **demo**: local hashed-keyword retrieval, quotes the best-matching passage, no AI provider call
- **No-evidence answer**: when nothing relevant is retrieved it says "not found" instead of guessing

## Quick Start

1. Install dependencies (Python 3.11):
```bash
uv sync --frozen --all-extras      # or: pip install -r requirements.txt
```

2. Run the server in loopback HTTP development mode (demo requires no provider key):
```bash
DOC_ASSISTANT_ALLOW_LOOPBACK_HTTP=1 uv run uvicorn main:app --port 8000
```

3. After provider approval under DEC-AIDOC-004, set the live variables below in the shell or a
   local `.env` (never commit it).

## Deeper tests

Property tests (Hypothesis, derandomized) and fault tests run with the other tests
(`test_properties.py`, `test_faults.py`). Two more are run by hand, on this machine only:

```bash
uv run python scripts/load.py   # 2 minutes of load on a local demo server; fails past its limits
python3 scripts/mutation.py     # mutation testing of the spend limits and the access gate
```

## Reviewer walkthrough

A short tour in demo mode: no provider key, no AI provider call.

### Try it

1. Run the two commands in "Quick Start" from the repository root, then open `http://localhost:8000`.
2. Click **Upload Document** and choose
   [`sample-documents/company-policy.txt`](sample-documents/company-policy.txt), a synthetic HR handbook.
3. Ask `วันลาพักร้อนกี่วัน` ("How many days of annual leave?").
4. Open the **sources** line under the answer.

The answer is a notice that no AI model was called, then one passage quoted from the handbook. It is
the whole best-matching chunk, not a short reply. Each source reads `[n] company-policy.txt (chunk m)`:
the uploaded file, and the position of a retrieved chunk in it, counted from 0. In demo mode `[1]` is
the quoted passage; the others are the next closest chunks. To check the answer, compare the quote
with item 2.3 (`ลาพักร้อน`) of the handbook. [`test_demo_engine.py`](test_demo_engine.py) asks this same
question and checks that the first source is `company-policy.txt`.

### Try the Thai synthetic documents

Two short Thai documents, written for this demo and not taken from any real company:
[`equipment-loan.txt`](sample-documents/thai-demo/equipment-loan.txt) (borrowing office equipment) and
[`travel-expense.txt`](sample-documents/thai-demo/travel-expense.txt) (travel expense claims).

1. Start the server as in "Quick Start". If it is already running, restart it, so that no earlier
   upload can answer the questions below.
2. Open `http://localhost:8000` and upload both files from `sample-documents/thai-demo/`, one at a time.
3. Ask the questions below and open the **sources** line under each answer.

**Answered, with a source.** The quoted passage contains the expected text, and `[1]` is the source shown.

| Question | Expected text in the quote | Source `[1]` |
|---|---|---|
| `ยืมโน้ตบุ๊กได้กี่วัน` | `ยืมโน้ตบุ๊กได้ครั้งละไม่เกิน 14 วัน` | `equipment-loan.txt (chunk 0)` |
| `คืนอุปกรณ์ช้าจะเป็นอย่างไร` | `จะงดสิทธิ์ยืมอุปกรณ์ 30 วัน` | `equipment-loan.txt (chunk 1)` |
| `เบิกค่าที่พักต่างจังหวัดได้คืนละเท่าไหร่` | `ไม่เกิน 1,400 บาทต่อคืน` | `travel-expense.txt (chunk 0)` |
| `ต้องส่งใบเสร็จภายในกี่วัน` | `ภายใน 15 วันหลังกลับจากเดินทาง` | `travel-expense.txt (chunk 1)` |

**Not enough information.** The documents do not cover these, so the answer is "ไม่พบข้อมูลที่เกี่ยวข้องในเอกสารที่อัปโหลด"
with no sources.

- `โบนัสประจำปีได้กี่เดือน`
- `รหัสผ่าน Wi-Fi คืออะไร`
- `เมนูอาหารกลางวันมีอะไรบ้าง`

**Where this breaks.** `เบิกค่าตั๋วเครื่องบินได้เท่าไหร่` (air tickets) is not covered either, but it shares
words with the travel rules, so demo mode quotes that passage instead of saying "not found". A quote
with a source shows where the text came from, not that it answers the question.

[`test_demo_engine.py`](test_demo_engine.py) runs every question in this section.

### How a document becomes a cited answer

| Step | What happens | Source |
|---|---|---|
| 1. Upload | `/upload` checks the file name, type and size. | [`main.py`](main.py) |
| 2. Extract and chunk | Text is extracted, whitespace is collapsed, and the text is cut into chunks of up to 500 characters with a 50-character overlap. Each chunk keeps its file name and number. | [`document_processor.py`](document_processor.py) |
| 3. Embed | Demo mode turns each chunk into a local hashed vector of its words and character trigrams. | [`demo_engine.py`](demo_engine.py) |
| 4. Store | Vectors, text and metadata go into an in-memory ChromaDB collection, one per demo session. | [`rag_engine.py`](rag_engine.py), [`demo_engine.py`](demo_engine.py) |
| 5. Retrieve | `/query` embeds the question the same way and gets the closest chunks (3 by default). If even the best one is too far away, the answer is "not found" with no sources. | [`rag_engine.py`](rag_engine.py) |
| 6. Answer | Demo mode quotes the best chunk. Live mode sends the chunks to the OpenAI model and tells it to cite them. | [`demo_engine.py`](demo_engine.py), [`rag_engine.py`](rag_engine.py) |
| 7. Cite | The response lists the file name, chunk number and text of every retrieved chunk. The page shows the file name and chunk number. | [`rag_engine.py`](rag_engine.py), [`static/index.html`](static/index.html) |

### Current limits

- The web page always uses demo mode, because it sends no access token.
- Demo retrieval matches words and characters, not meaning, so a paraphrase can return "not found".
- The distance cut-off checks only the best chunk, so the other listed sources may be unrelated.
- Citations give a chunk number, not a page or line number.
- Scanned PDFs are not supported (no OCR), DOCX tables are not read, and TXT files must be UTF-8.
- Files are limited to 10 MiB and questions to 2,000 characters.
- Indexes are in memory: a demo session expires after an hour, and a restart clears everything.
- Demo mode can quote a passage that shares words with the question but does not answer it.
- Live mode accepts only two of the bundled documents and fixed questions (see "Live evaluation inputs").

## Access and spend control

The provider key is never spent for anonymous callers.

| Variable | Default | Meaning |
|---|---|---|
| `OPENAI_API_KEY` | unset | An admitted request that needs a provider call returns 503 when the key is missing. |
| `DOC_ASSISTANT_ACCESS_TOKEN` | unset | Shared secret, at least 24 characters. Callers sending `Authorization: Bearer <token>` get live mode; everyone else gets demo mode. Unset or short = nobody gets live mode. |
| `DOC_ASSISTANT_ALLOW_LIVE_PROVIDER` | unset | Enable the synthetic provider evaluation only after approval. Set to `1`. |
| `DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE` | 10 | Live requests per client IP per minute (429 + `Retry-After` above it). |
| `DOC_ASSISTANT_DEMO_RATE_LIMIT_PER_MINUTE` | 30 | Demo requests per client IP per minute. |
| `DOC_ASSISTANT_DAILY_REQUEST_CAP` | 200 | Live uploads + queries per UTC day across workers using the same budget file. An invalid value stops live requests (503). |
| `DOC_ASSISTANT_BUDGET_DB` | `chroma-data/live-budget.sqlite3` next to the app | SQLite budget file on a writable local disk. Relative paths resolve from the app directory. Create the parent directory for a custom path before starting. |
| `DOC_ASSISTANT_ALLOW_LOOPBACK_HTTP` | unset | Set to `1` for direct loopback HTTP development. Hosted demo uploads require HTTPS. |
| `SENTRY_DSN` | unset | Error reporting; off when unset. |
| `CORS_ALLOW_ORIGINS` | `http://localhost:8000` | Comma-separated allowed origins. |

Before provider work, a live upload or query reserves both its per-client UTC-minute allowance
and its shared UTC-day allowance in one SQLite transaction. Accepted attempts count even when the
provider later fails. A busy, corrupt or unavailable budget returns 503 before provider work. The
database stores counter windows and daily keyed client hashes. Live counters survive restarts on
the same local volume. A multi-host deployment needs a central budget service. [SQLite transactions](https://www.sqlite.org/lang_transaction.html) · [SQLite network filesystem limitations](https://www.sqlite.org/useovernet.html)

Demo rate limiting uses separate process-local counters. At capacity, a new client receives 429
until a slot expires. The web UI at `/` runs in demo mode.
Each demo browser gets a separate index when its first non-empty upload succeeds. The process
supports 32 active demo sessions and 2,000 demo chunks in total. A full demo returns HTTP 507.
A session expires an hour after creation. Expired indexes are deleted on the next demo request,
and all indexes are lost on restart. The demo uses synthetic documents.

HTTPS demo sessions use a host-only, Secure, HttpOnly, SameSite=Strict cookie. When local HTTP
development is enabled, the separate development cookie requires a loopback host and client address.
Keep the same browser session for upload, query and stats. All three routes return
`Cache-Control: private, no-store` for successful responses.

### Live evaluation inputs

The provider remains disabled until explicitly enabled. With live evaluation enabled, uploads must
match the bundled `company-policy.txt` or `thai-legal-contract.txt` by filename, byte length, and
SHA-256. The accepted questions are the exact strings below.

- `What is the refund policy?`
- `วันลาพักร้อนกี่วัน`
- `เงื่อนไขการยกเลิกสัญญาคืออะไร?`
- `ค่าชดเชยได้เท่าไหร่?`

An unapproved file or question returns 403 before quota reservation and provider work. A live
request with evaluation disabled returns 503. The browser UI uses demo mode for local retrieval.

## API Endpoints

### Upload a live evaluation document
```bash
curl -X POST http://localhost:8000/upload \
  -H "Authorization: Bearer $DOC_ASSISTANT_ACCESS_TOKEN" \
  -F "file=@sample-documents/company-policy.txt"
```

### Query Knowledge Base
```bash
curl -X POST http://localhost:8000/query \
  -H "Authorization: Bearer $DOC_ASSISTANT_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"question": "วันลาพักร้อนกี่วัน", "top_k": 3}'
```

Leave out the `Authorization` header to use demo mode. If calling it from `curl`, save the cookie
with `-c <cookie-jar>` on upload and pass the same jar with `-b <cookie-jar>` on query and stats.
Wait for the first upload to return its cookie before sending requests for that session.

### Get Stats
```bash
curl http://localhost:8000/stats
```

## Architecture

```
Client → FastAPI → Document Processor → ChromaDB (in memory)
  live: bearer token → provider enabled → synthetic input check → quota → OpenAI embeddings and answers
  demo: rate limit → local hashed embeddings → best-matching passage quoted
```

## Tech Stack

- **Backend**: FastAPI (Python)
- **Vector DB**: ChromaDB
- **LLM**: OpenAI `gpt-6-luna`
- **Embeddings**: OpenAI text-embedding-3-small
- **Document Parsing**: pypdf, python-docx

## Local checks

The same checks CI runs (offline; the provider is always mocked or unset):

```bash
uv sync --frozen --all-extras
uv run ruff check . && uv run ruff format --check .
uv run mypy .
uv run pytest -q --cov
```

The tests cover live evaluation with a fake provider (`test_provider_policy.py`), the access gate and
browser session isolation (`test_access_gate.py`), rate limits (`test_spend_limits.py`),
the demo engine (`test_demo_engine.py`), upload bounds
(`test_upload_safety.py`), API contracts (`test_api_contract.py`), the prompt/data boundary for
retrieved documents (`test_prompt_injection_boundary.py`) and the Sentry scrubber
(`test_observability.py`). Answer quality with a real provider still needs a separate evaluation.

The browser regression `test_ui_safety.cjs` serves the real HTML against synthetic responses and
needs Playwright with Chromium: `node test_ui_safety.cjs`. It is not run in CI.
