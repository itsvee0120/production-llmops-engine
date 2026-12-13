# AI Prompt Log

## Phase 0: Secrets setup
- **Prompt:** "read folder, update requirement, rules and guardrail. Once done, initialize phase 0 to 2. Stop when encounter issues or decision need my judgement"
- **Generated:** tightened `.gitignore` (build/cache/OS files) and Claude Code deny rules (nested `.env`, git/uv/docker/pytest commands).
- **Bugs/issues:** writing `.env.example` was blocked by a permission deny rule (not one of the project rules).
- **Fixes:** user created `.env.example` manually with the placeholder keys; `git status` confirmed `.env` is not tracked.

## Phase 1: Project setup
- **Prompt:** same as Phase 0.
- **Generated:** package layout (`src/`, `src/cache/`, `src/telemetry/`, `src/agent/`, `tests/` with `__init__.py`), `README.md` stub; user ran `uv init --bare`, `uv python pin 3.11`, `uv add ...`.
- **Bugs/issues:** `uv init --bare` set `requires-python = ">=3.13"` (machine default), so `uv python pin 3.11` failed.
- **Fixes:** changed `requires-python` to `">=3.11"`; pin and install then succeeded (Python 3.11.2).

## Phase 2: Config
- **Prompt:** same as Phase 0, plus user decisions: plain Pydantic + python-dotenv, fail fast on missing keys, `ANTHROPIC_MODEL` defaulting to `claude-haiku-5-5`.
- **Generated:** `src/config.py`: frozen `Settings` model (secrets as `SecretStr`, non-empty check, threshold in (0, 1]), `max_cosine_distance = 1 - threshold`, cached `get_settings()`.
- **Bugs/issues:** none found.
- **Fixes:** none.

## Phase 3: Semantic cache
- **Prompt:** "ye" (go ahead with Phase 3 using a real local Redis Stack container for tests).
- **Generated:** `src/cache/semantic_cache.py` (HNSW/COSINE/DIM 384 index, M=16, EF_CONSTRUCTION=200, normalized embeddings, 24h TTL, hit iff `distance <= 1 - threshold`, bypass guards for force_refresh / time-relative / user-specific queries); `tests/test_semantic_cache.py` (Tests 1-4, skip if Redis unreachable).
- **Bugs/issues:**
  1. First run: all tests skipped because Docker Desktop was not running.
  2. Test 2 failed: all-MiniLM-L6-v2 gives the assignment's example pair ("How do I reset my password?" vs "What are the steps to change my login password?") similarity 0.760633, below the 0.95 threshold.
  3. pytest-asyncio warned that `asyncio_default_fixture_loop_scope` was unset.
- **Fixes:**
  1. User started Docker Desktop and the Redis Stack container.
  2. User decision: keep threshold 0.95 (no false positives) and use a closer rewording in Test 2 ("How can I reset my password?"); README will state the limitation.
  3. Set `asyncio_default_fixture_loop_scope = "function"` in `pyproject.toml`.
- **Result:** `uv run pytest tests/test_semantic_cache.py -v`: 4 passed.

## Phase 4: Tracing
- **Prompt:** "next".
- **Generated:** `src/telemetry/tracing.py` (Langfuse v5 OTel-based `Tracer`: root `chat-request` trace with session id via `propagate_attributes`, child spans "Semantic Cache Lookup", "LLM Generation" (model, usage, USD cost), "Tool Execution"; latency_ms and ERROR level on each span; Haiku 5.5 pricing $0.10/$0.50 per MTok from official docs); `tests/test_tracing.py` (Test 5, in-memory OTel exporter, no network).
- **Bugs/issues:** none found in tests. Noted: the installed Langfuse SDK reads `LANGFUSE_BASE_URL`, not `LANGFUSE_HOST`; harmless because `host=` is passed explicitly from settings. (Correction: this was wrong, see Phase 8.)
- **Fixes:** none.
- **Result:** `uv run pytest -v`: 5 passed.

## Phase 5: Agent
- **Prompt:** "done" + user decisions: live-data mock tools only (policies in system prompt so how-to answers stay cacheable), async backend.
- **Generated:** `src/agent/tools.py` (strict-schema mock tools: `get_service_status`, `get_oncall`, `lookup_ticket`); `src/agent/backend.py` (`AgentBackend.chat`: traced cache lookup via `asyncio.to_thread`, manual Claude tool loop on `claude-haiku-5-5` with effort `low`, one generation span per call and one tool span per tool, caches only non-bypassed, tool-free, non-refused answers).
- **Bugs/issues:**
  1. First draft marked non-cacheable answers by appending fake names ("refusal", "max_rounds") to `tools_used`, polluting trace metadata (caught in review before running).
  2. Smoke test: Langfuse export failed with 401 Unauthorized (wrong Langfuse credentials in `.env`).
  3. First request ~10-11 s: embedding model loads lazily on first use.
- **Fixes:**
  1. Added an explicit `cacheable` flag to `ChatResult`.
  2. User created new Langfuse API keys; `auth_check()` returned True and the re-run had no export errors.
  3. Deferred to Phase 6: warm the embedding model at API startup.
- **Result:** smoke run: miss 1584 ms / $0.000137 (force_refresh), paraphrase hit 10.2 ms / $0 (similarity 0.9977), tool query not cached.

## Phase 6: API
- **Prompt:** "next".
- **Generated:** `src/main.py` (`POST /api/chat`, `GET /health` with 503 when Redis is down, `GET /metrics`, startup warm-up of the embedding model, Langfuse flush on shutdown); `tests/test_health_e2e.py` (Test 6 plus a 503 test, dummy keys).
- **Bugs/issues:**
  1. Metrics flaw in the AI draft: savings were estimated from the average of misses seen since startup, so a live run whose hit came before any miss reported 0 latency and cost saved.
  2. `get_trace_url` makes a blocking network call on first use, inside a request.
  3. `ensure_index` queried Redis for index info on every chat request.
  4. Cache-hit latency on the live server is higher than in a standalone benchmark (see below). Cause not found.
- **Fixes:**
  1. Each cache entry now stores the original call's cost and latency, and each hit reports its own savings. `Metrics.record` before/after:
     ```diff
      self.total_queries += 1
     -if result.cached:
     -    self.cache_hits += 1
     -    # Saving = average cost/latency of a real model call minus what the hit cost.
     -    if self.miss_count:
     -        avg_latency = self.miss_latency_ms_total / self.miss_count
     -        self.latency_saved_ms += max(avg_latency - result.latency_ms, 0.0)
     -        self.cost_saved_usd += self.miss_cost_usd_total / self.miss_count
     -else:
     -    self.miss_count += 1
     -    self.miss_latency_ms_total += result.latency_ms
     -    self.miss_cost_usd_total += result.cost_usd
     +self.cache_hits += int(result.cached)
     +self.total_cost_usd += result.cost_usd
     +self.latency_saved_ms += result.latency_saved_ms
     +self.cost_saved_usd += result.cost_saved_usd
     ```
  2. The trace URL prefix is resolved once, in the background, at startup.
  3. The index check runs once per process.
  4. Open: no code change. Re-measure in Docker in Phase 8.
- **Latency investigation (Windows, live server):** 60 hits: median 24.5 ms, p95 28.8 ms, max 30.4 ms, so the median is just under the 25 ms target but the p95 is over it and the sub-20 ms aim is missed. The same backend code in a standalone script: median 9.1 ms, p95 12.2 ms. Stage timers on the live server put 20.7 of 23.6 ms in the embedding call. Redis, tracing, worker threads and torch thread count were ruled out; keeping the server window focused did not help either.
- **Result:** `uv run pytest -v`: 7 passed. Live run: 1 miss (1600 ms, $0.0001296) then 5 paraphrase hits (similarity 0.9977); `/metrics` showed 83.33% hit rate, 7.724 s and $0.000648 saved.

## Phase 7: AI audit
- **Prompt:** "next". The audited code is the AI draft from Phases 3-6. Initial prompt: "read folder, update requirement, rules and guardrail. Once done, initialize phase 0 to 2. Stop when encounter issues or decision need my judgement"; the later phases were started with "ye" (Phase 3), "next" (4, 6) and "done" (5), working from the project plan and assignment spec.
- **Generated:** two fixes (below) and `tests/test_audit.py` (12 test cases: bypass guards, truncated answers, concurrent async spans).

| Check | Finding |
|---|---|
| Distance vs similarity inversion | Not present: a hit needs `distance <= 1 - threshold` |
| Detached async spans | Not present. Test 5 only covered synchronous code, so a test with two overlapping async requests was added; every span stayed in its own trace |
| Cache pollution: truncated answers | **Flaw 1**, fixed |
| Cache pollution: time-relative and user-specific queries | **Flaw 2**, fixed |
| Cache collisions (similar wording, different answer) | None in 6 pairs at the 0.95 threshold; the closest was "Can I deploy without approval?" vs "with approval?" at 0.9284 |
| Docker root user, `.env` in image | Not applicable yet; audit in Phase 8 |

- **Flaw 1: truncated answers were cached** (`src/agent/backend.py`, Phase 5 draft). Any stop reason other than `tool_use` or `refusal` counted as a finished answer, so a reply cut off at `max_tokens` would be stored and served for 24 h.
  ```diff
   if response.stop_reason != "tool_use":
       result.response = _text_of(response.content)
  +    if response.stop_reason != "end_turn":  # e.g. max_tokens: the answer is cut off
  +        result.cacheable = False
       return result
  ```
- **Flaw 2: bypass guards missed common wording** (`src/cache/semantic_cache.py`, Phase 3 draft). "What is the time?", "currently", "this month", "my name is ...", "my open ticket" and "employee 48213" were not matched, so those answers could be cached and served to other users.
  ```diff
  -    r"\b(right now|at the moment|today|tonight|tomorrow|yesterday|"
  -    r"current (time|date)|what time is it|this (morning|afternoon|evening|week))\b",
  +    r"\b(now|currently|latest|at the moment|today|tonight|tomorrow|yesterday|"
  +    r"current (time|date)|what time is it|what(['’]s| is) the (time|date)|"
  +    r"(this|last|next) (morning|afternoon|evening|night|week|month|quarter|year))\b",
  ```
  ```diff
  -    re.compile(r"\bmy (account|order|ticket|tickets|salary|balance|schedule|pto|calendar|manager)\b", re.IGNORECASE),
  +    re.compile(r"\b(employee|user|customer|badge)\s*(id|number)?\s*[:#]?\s*\d+", re.IGNORECASE),  # short ids
  +    re.compile(
  +        r"\bmy (\w+ )?(accounts?|orders?|tickets?|salary|balance|schedule|pto|calendar|manager|"
  +        r"name|email|phone|address|role|permissions|paycheck)\b",
  +        re.IGNORECASE,
  +    ),
  ```
- **How they were found:** code review, not a live failure. The new tests were only run against the fixed code.
- **Known limits:** the guards are patterns, so some wording still gets past them (e.g. "I'm Jane"). Full messages, including any personal data, are still sent to hosted Langfuse as trace input.
- **Also found earlier:** the savings metric flaw, with its diff, is under Phase 6.
- **Result:** `uv run pytest -v`: 19 passed.

## Phase 8: Containerization
- **Prompt:** "go next".
- **Generated:** `Dockerfile` (two stages, uv, embedding model included in the image, non-root `appuser`, healthcheck), `docker-compose.yml` (`api` and `redis`, healthchecks, `service_healthy` dependency, Redis on an internal network with a persistent volume), `.dockerignore`. `pyproject.toml`: CPU-only PyTorch on Linux (removes the CUDA packages from the lockfile) and pytest moved to a dev group.
- **Bugs/issues:**
  1. **Flaw 3, wrong Langfuse host** (`src/telemetry/tracing.py`, Phase 4 draft). `trace_url` was empty in Docker and Langfuse answered 401 "Confirm that you've configured the correct host", so no traces were saved. The SDK reads the `LANGFUSE_BASE_URL` environment variable before the `host=` argument, so our `LANGFUSE_HOST` setting could be silently overridden. That hid the configuration problem when running outside Docker.
  2. The first `/health` request got an empty reply because it was sent while the API was still starting.
- **Fixes:**
  1. Pass `base_url=`, which takes priority over the environment variable; add a regression test; user checked `LANGFUSE_HOST` in `.env`.
     ```diff
     -        host=settings.langfuse_host,
     +        base_url=settings.langfuse_host,  # not `host=`: a LANGFUSE_BASE_URL env var would silently override it
     ```
  2. No code change; start with `docker compose up --build -d --wait`.
- **Docker audit (open from Phase 7):** the container runs as uid 10001 (`appuser`), `/app` holds only `.venv` and `src`, and no `.env` file was found in the folders `appuser` can read. The final stage copies only `src` from the project.
- **Cache-hit latency in Docker (open from Phase 6):** 60 hits: median 7.7 ms, p95 10.8 ms, max 25.6 ms. The sub-20 ms aim is met at the median and p95. The slower hits only appeared when running the server directly on Windows; the cause is still unknown.
- **Result:** both containers healthy, `/health` returned 200, `uv run pytest -v`: 20 passed, trace link works with no export errors. Image size 2.9 GB.

## Phase 9: UI
- **Prompt:** "next".
- **Generated:** `src/app.py` (Streamlit cockpit: chat with "Force Cache Bypass" checkbox, HIT/MISS badges with latency and cost, four counters from `/metrics`, trace panel with span waterfall and Langfuse link); `ui` service in `docker-compose.yml` (same Dockerfile, talks to the API over HTTP, gets no secrets). `/api/chat` now also returns `spans` (name, start, duration) for the waterfall; the concurrency test checks that steps of parallel requests do not mix.
- **Bugs/issues:** none found, but the page itself was not checked (see Result).
- **Fixes:** none.
- **Result:** `api`, `redis` and `ui` containers healthy. Not verified: how the page renders, the badges and waterfall in a browser, and span nesting in the Langfuse dashboard.

## Phase 10: QA run
- **Prompt:** "next" (same message as the end of Phase 9).
- **Generated:** nothing new.
- **Bugs/issues:** none found.
- **Fixes:** none.
- **Result:** `uv run pytest -v`: 20 passed in 30.83 s, no skips. Covers the assignment's Tests 1-6. Test 2 uses a closer paraphrase than the assignment's example (see Phase 3).
