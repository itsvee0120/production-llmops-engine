# production-llmops-engine

An internal operations assistant built to be cheap and observable. Reworded repeat questions are answered from a Redis vector cache instead of the model, and every request is traced in Langfuse.

**Stack:** Python 3.11, uv, FastAPI, Redis Stack (RediSearch), sentence-transformers (`all-MiniLM-L6-v2`), Claude (`claude-haiku-5-5`), Langfuse, Streamlit, Docker Compose.

| Measured cache-hit latency | Result |
|---|---|
| Docker on a local PC, 60 hits | median 7.7 ms, p95 10.8 ms, max 25.6 ms |
| DigitalOcean Droplet, 29 hits | all at or below 17.9 ms |

The same questions took about 1.3 to 1.7 s when answered by the model. Latency is measured inside the API and excludes the network between browser and server.

## 1. System architecture

```mermaid
flowchart TD
    user([User browser]) -->|port 8501| ui[Streamlit cockpit<br/>ui container]
    ui -->|HTTP, internal| api[FastAPI<br/>api container]
    api --> guard{Bypass guard:<br/>force refresh, time-relative,<br/>user-specific?}
    guard -->|no| cache[(Semantic cache check<br/>Redis vector search)]
    guard -->|yes, skip cache| llm[Claude + tool dispatch]
    cache -->|hit: similarity >= 0.95| response([Response])
    cache -->|miss| llm
    llm --> cacheable{Complete answer,<br/>no tools used,<br/>not bypassed?}
    cacheable -->|yes| store[(Store in Redis,<br/>24 h TTL)]
    cacheable -->|no| response
    store --> response
    api -.->|async span export| langfuse[[Langfuse cloud]]
```

The single-server deployment has no cloud load balancer: the server's public port 8501 takes its place.

Each request produces one Langfuse trace, `chat-request`, carrying the session ID, the input and the cache result. Its child spans are:

| Span | Records |
|---|---|
| `Semantic Cache Lookup` | hit or miss, similarity, bypass reason, latency |
| `LLM Generation` (one per model call) | model, input and output tokens, USD cost, latency |
| `Tool Execution` (one per tool call) | tool name, arguments, result, latency |

The Langfuse SDK exports spans from a background thread in the API process, so there is no separate exporter container.

### API

| Endpoint | Purpose |
|---|---|
| `POST /api/chat` | `{"message", "session_id", "force_refresh"}` → answer, cache result, tokens, cost, trace link, span timings |
| `GET /health` | 200 when Redis is reachable, otherwise 503 |
| `GET /metrics` | queries, hit rate, latency and dollars saved since the API started |

## 2. Containerization and deployment

**`Dockerfile`, two stages:**
1. `builder` installs the locked dependencies with uv and downloads the embedding model.
2. `runtime` copies only the virtual environment, the model and `src/`. It contains no uv, build cache, tests or `.env`.

**Permissions:** the container runs as `appuser` (uid 10001). Application files belong to root, so the running app cannot change its own code. `.dockerignore` keeps `.env`, `.git` and `.venv` out of the build.

**`docker-compose.yml`:**

| Service | Waits for | Networks | Published port |
|---|---|---|---|
| `redis` | - | `private` | none |
| `api` | `redis` healthy | `private`, `public` | 127.0.0.1:8000 (that machine only) |
| `ui` | `api` healthy | `public` | 8501 |

- `private` is an internal network without internet access. Only the API can reach Redis.
- The `ui` container receives no API keys.
- Redis data is kept in the `redis-data` volume.
- Every service has a health check.
- On Linux, PyTorch is installed from its CPU-only index, which leaves out the CUDA packages.

**Cloud:** the same Compose stack runs on a DigitalOcean Droplet (Ubuntu). It is served over plain HTTP and has no login.

## 3. Semantic cache specification

| Parameter | Value |
|---|---|
| Embedding | `all-MiniLM-L6-v2`, 384 dimensions, float32, L2-normalized |
| Index | HNSW (approximate nearest neighbour), cosine metric |
| `M` | 16: maximum graph links per node. Higher improves recall and uses more memory |
| `EF_CONSTRUCTION` | 200: candidates considered while building. Higher gives a better graph and slower inserts |
| Query | KNN with k = 1 |
| TTL | 24 hours |

**Distance is not similarity.** RediSearch returns the cosine *distance*, where 0 means identical:

```
distance   = 1 - cos(a, b) = 1 - (a · b) / (|a| |b|)
similarity = 1 - distance

hit  ⇔  similarity >= 0.95  ⇔  distance <= 0.05
```

Comparing the distance directly with 0.95 would turn almost every unrelated question into a hit.

**Why 0.95?** Questions with different answers can still score high. Measured with this model:

| Pair | Similarity | Result |
|---|---|---|
| "**How do** I ..." / "**How can** I request access to the staging Kubernetes cluster?" | 0.998 | hit |
| "Can I deploy **without** / **with** approval?" | 0.928 | miss (correct) |
| "... access to the **staging** / **production** Kubernetes cluster?" | 0.879 | miss (correct) |
| "How do I reset my password?" / "What are the steps to change my login password?" | 0.761 | miss (a missed saving) |

The last row is the assignment's own paraphrase example. Catching it would need a threshold low enough to mix up the two pairs above it, so only close rewordings hit.

**Never cached:**
- requests with `force_refresh`, which neither read nor write the cache
- time-relative questions ("right now", "this month")
- questions with personal details (email addresses, long numbers, "my ticket")
- answers that used a live-data tool
- refused or cut-off answers

## 4. Environment and secrets

Copy `.env.example` to `.env` and fill it in. `.env` is ignored by git and by Docker builds. Compose passes the values to the API container when it starts.

| Variable | Required | Description |
|---|---|---|
| `ANTHROPIC_API_KEY` | yes | Claude API key |
| `LANGFUSE_PUBLIC_KEY` | yes | Langfuse project public key |
| `LANGFUSE_SECRET_KEY` | yes | Langfuse project secret key |
| `LANGFUSE_HOST` | no | Must match your Langfuse region. Default `https://cloud.langfuse.com` (EU); US is `https://us.cloud.langfuse.com` |
| `ANTHROPIC_MODEL` | no | Default `claude-haiku-5-5`. Costs are only calculated for this model |
| `SEMANTIC_CACHE_THRESHOLD` | no | Default `0.95` |
| `REDIS_URL` | no | Compose always uses `redis://redis:6379/0`. Outside Docker the default is `redis://localhost:6379/0` |

The API refuses to start if a required key is missing or empty.

## 5. Running it

**Local, with Docker:**

```bash
cp .env.example .env        # then add your keys
docker compose up --build -d --wait
docker compose ps
curl -f http://localhost:8000/health
```

Open http://localhost:8501 for the cockpit. Stop it with `docker compose down`.

**Tests:**

```bash
uv sync
docker run -d --name redis-test -p 6379:6379 redis/redis-stack-server:latest
uv run pytest -v
```

The tests never call Claude or Langfuse. The cache and health tests need the local Redis and are skipped if it is not running.

| File | Covers |
|---|---|
| `tests/test_semantic_cache.py` | exact hit, paraphrase hit, unrelated miss, forced bypass |
| `tests/test_tracing.py` | span nesting, tokens, cost and latency; Langfuse host setting |
| `tests/test_health_e2e.py` | health endpoint with and without Redis |
| `tests/test_audit.py` | bypass guards, cut-off answers, spans of concurrent requests |

**Cloud, on a fresh Ubuntu server** (a 4 GB machine is a reasonable size):

```bash
curl -fsSL https://get.docker.com | sh
git clone https://github.com/itsvee0120/production-llmops-engine.git
cd production-llmops-engine
nano .env                   # add your keys
chmod 600 .env
docker compose up --build -d --wait
curl -f http://localhost:8000/health
```

The cockpit is then at `http://<server-ip>:8501`.

## 6. AI audit summary

The code was drafted with Claude Code and then audited. The audit log, with before/after diffs, is in [`ai_prompt_log.md`](ai_prompt_log.md).

| Flaw in the AI draft | Effect | Fix |
|---|---|---|
| Answers cut off at the token limit were cached | An incomplete answer could be served for 24 hours | Cache only answers that finish normally |
| Bypass guards missed common wording ("What is the time?", "my open ticket") | Time-dependent or personal answers could be cached and shared | Wider patterns, with tests |
| The Langfuse SDK let an environment variable override the configured host | Traces from Docker were rejected (401) and lost | Pass `base_url` explicitly, with a regression test |
| Savings were estimated from earlier misses | Savings showed 0 if a hit came first after a restart | Store the original cost and latency with each cache entry |

Checked and found correct: distance vs similarity handling, span nesting across concurrent async requests, non-root container, no `.env` in the image.

## Known limitations

- Bypass guards are patterns, so some personal wording ("I'm Jane") still gets past them.
- Full messages are sent to Langfuse as trace input, including any personal data a user types.
- The operations tools return mock data.
- `/metrics` counters reset when the API restarts.
- Running the API directly on Windows gave slower cache hits (median about 24 ms) than in Docker. The cause was not found.
