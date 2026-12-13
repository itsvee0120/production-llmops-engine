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
