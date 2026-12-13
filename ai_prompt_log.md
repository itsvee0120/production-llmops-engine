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
- **Bugs/issues:** none found in tests. Noted: the installed Langfuse SDK reads `LANGFUSE_BASE_URL`, not `LANGFUSE_HOST`; harmless because `host=` is passed explicitly from settings.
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
