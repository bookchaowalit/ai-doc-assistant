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

---

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `OPENAI_API_KEY` | Live mode only | OpenAI API key. Without it the app still runs in demo mode. |
| `DOC_ASSISTANT_ACCESS_TOKEN` | Live mode only | Shared secret (>= 24 chars) callers send as `Authorization: Bearer ...`. Without it nobody can spend the OpenAI key. |
| `DOC_ASSISTANT_DAILY_REQUEST_CAP` | No (200) | Live uploads + queries per UTC day; invalid value stops live requests. |
| `DOC_ASSISTANT_RATE_LIMIT_PER_MINUTE` | No (10) | Live requests per client IP per minute. |
| `DOC_ASSISTANT_DEMO_RATE_LIMIT_PER_MINUTE` | No (30) | Demo requests per client IP per minute. |
| `DOC_ASSISTANT_ALLOW_LOOPBACK_HTTP` | No | Local development only. Keep unset for hosted deployments. |
| `SENTRY_DSN` | No | Error reporting (Sentry org `personal-yu0`); off when unset. |

See README "Access and spend control".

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
