# Deployment Guide — RAG Demo

## Option 1: Railway (Recommended — Easiest)

### Prerequisites
- [Railway](https://railway.app) account
- Railway CLI installed (`npm i -g @railway/cli`)

### Steps
1. Login: `railway login`
2. Create project: `railway init`
3. Add environment variable:
   ```bash
   railway variables set OPENAI_API_KEY="sk-your-key-here"
   ```
4. Deploy:
   ```bash
   railway up
   ```
5. Get URL:
   ```bash
   railway domain
   ```

### Cost: ~$5/month (hobby plan)

---

## Option 2: Render

### Prerequisites
- [Render](https://render.com) account
- GitHub repo connected

### Steps
1. Push `infra/rag-demo/` to GitHub
2. Go to Render Dashboard → New → Web Service
3. Connect your repo
4. Configure:
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `uvicorn main:app --host 0.0.0.0 --port $PORT`
5. Add Environment Variable:
   - Key: `OPENAI_API_KEY`
   - Value: `sk-your-key-here`
6. Add Persistent Disk:
   - Mount path: `/app/chroma-data`
   - Size: 1 GB
7. Deploy!

### Cost: Free tier available, $7/month for persistent disk

---

## Option 3: Docker (Any Platform)

### Build
```bash
docker build -t rag-demo .
```

### Run
```bash
docker run -d \
  --name rag-demo \
  -p 8000:8000 \
  -e OPENAI_API_KEY="sk-your-key-here" \
  -v rag-data:/app/chroma-data \
  rag-demo
```

### Access
The container listens on port 8000. Serve demo uploads through HTTPS. If TLS terminates
at a proxy, restrict the forwarded headers to trusted proxy addresses and make sure the app
receives the original HTTPS scheme. [FastAPI proxy configuration](https://fastapi.tiangolo.com/advanced/behind-a-proxy/)

The `rag-data` volume in the example keeps the default live budget file across container
replacement. It must be writable by the container's UID 65532. Mount the same local volume for
workers that share a provider allowance. Review the budget storage plan before enabling live mode
across hosts. To start counting from the correct baseline when replacing the older in-memory
limiter, cut over at the UTC day boundary. When rolling back to the old limiter, keep live access
paused until the next UTC day if the previous counters cannot be carried forward.

If a clock correction makes the host time earlier than a recorded budget window, live admission
returns 503. Verify the UTC clock and reconcile the recorded window against provider usage before
resuming live requests. Preserve the budget file during that investigation.

---

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `OPENAI_API_KEY` | Live mode only | OpenAI API key. Without it the app still runs in demo mode. |
| `DOC_ASSISTANT_ACCESS_TOKEN` | Live mode only | Shared secret (>= 24 chars) callers send as `Authorization: Bearer ...`. Without it nobody can spend the OpenAI key. |
| `DOC_ASSISTANT_ALLOW_LIVE_PROVIDER` | Live evaluation only | Defaults to disabled. Set to `1` only after approval under DEC-AIDOC-004. |
| `DOC_ASSISTANT_DAILY_REQUEST_CAP` | No (200) | Live uploads and queries per UTC day across processes using the same budget file. Invalid values stop live requests. |
| `DOC_ASSISTANT_BUDGET_DB` | No | Defaults to `chroma-data/live-budget.sqlite3` next to the app. A custom path needs a writable, pre-provisioned directory on a local volume. |
| `DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE` | No (10) | Live requests per client IP per minute. |
| `DOC_ASSISTANT_DEMO_RATE_LIMIT_PER_MINUTE` | No (30) | Demo requests per client IP per minute. |
| `DOC_ASSISTANT_ALLOW_LOOPBACK_HTTP` | No | Local development only. Keep unset for hosted deployments. |
| `SENTRY_DSN` | No | Error reporting (Sentry org `personal-yu0`); off when unset. |

See README "Access and spend control".

The post-deployment smoke steps below exercise the local demo. For an approved live evaluation,
use the bearer token and a versioned fixture and question from the README. Disable the evaluation
by unsetting `DOC_ASSISTANT_ALLOW_LIVE_PROVIDER` and restarting the service.

---

## Post-Deployment

1. **Test the API**:
   ```bash
   curl https://your-domain.com/health
   ```

2. **Upload sample documents** (one request per file):
   ```bash
   demo_cookie_jar="$(mktemp)"
   curl -c "$demo_cookie_jar" -X POST https://your-domain.com/upload -F "file=@sample-documents/company-policy.txt"
   curl -b "$demo_cookie_jar" -c "$demo_cookie_jar" -X POST https://your-domain.com/upload -F "file=@sample-documents/thai-legal-contract.txt"
   ```

3. **Try a query**:
   ```bash
   curl -b "$demo_cookie_jar" -X POST https://your-domain.com/query \
     -H "Content-Type: application/json" \
     -d '{"question": "ค่าชดเชยได้เท่าไหร่?", "top_k": 3}'
   ```

4. **Update portfolio landing page** to point to the live demo URL

---

## Cost Breakdown

| Component | Monthly Cost |
|-----------|-------------|
| Railway/Render hosting | $5-7 |
| OpenAI API (light usage) | $5-10 |
| **Total** | **$10-17/month** |

For demo purposes with minimal queries, expect ~$10/month.
