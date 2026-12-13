# AI Audit Log

The code in `src/`, the tests and the Docker files were drafted with an AI coding assistant (Claude Code). This log records the audit of that draft: what was checked, the flaws found, and the fixes.

## Checks

| Check | Finding |
|---|---|
| Distance vs similarity inversion | Not present: a hit needs `distance <= 1 - threshold` |
| Detached async spans | Not present: in a test with two overlapping async requests, every span stayed in its own trace |
| Cache pollution: truncated answers | **Flaw 1**, fixed |
| Cache pollution: time-relative and user-specific queries | **Flaw 2**, fixed |
| Tracing configuration | **Flaw 3**, fixed |
| Savings metrics | **Flaw 4**, fixed |
| Cache collisions (similar wording, different answer) | None in 6 pairs at the 0.95 threshold; the closest was "Can I deploy without approval?" vs "with approval?" at 0.9284 |
| Docker root user | Not present: the container runs as uid 10001 (`appuser`) |
| `.env` in the image | Not present: the final stage copies only `src/` from the project, and no `.env` file was found in the folders `appuser` can read |

## Flaw 1: truncated answers were cached

`src/agent/backend.py`. Any stop reason other than `tool_use` or `refusal` counted as a finished answer, so a reply cut off at `max_tokens` would be stored and served for 24 hours. Found by code review.

```diff
 if response.stop_reason != "tool_use":
     result.response = _text_of(response.content)
+    if response.stop_reason != "end_turn":  # e.g. max_tokens: the answer is cut off
+        result.cacheable = False
     return result
```

## Flaw 2: bypass guards missed common wording

`src/cache/semantic_cache.py`. "What is the time?", "currently", "this month", "my name is ...", "my open ticket" and "employee 48213" were not matched, so those answers could be cached and served to other users. Found by code review.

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

## Flaw 3: the configured Langfuse host could be overridden

`src/telemetry/tracing.py`. The Langfuse SDK reads the `LANGFUSE_BASE_URL` environment variable before the `host=` argument, so the `LANGFUSE_HOST` setting could be silently overridden. This surfaced when the stack ran in Docker: Langfuse answered 401 ("Confirm that you've configured the correct host") and the traces were lost. Found in a live run.

```diff
-        host=settings.langfuse_host,
+        base_url=settings.langfuse_host,  # not `host=`: a LANGFUSE_BASE_URL env var would silently override it
```

## Flaw 4: savings showed 0

`src/main.py`. Savings were estimated from the average of the misses seen since startup, so a cache hit that came before any miss reported no savings. Each cache entry now stores the cost and latency of the original call. Found in a live run.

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

## Verification

- `uv run pytest -v`: 20 passed. Flaws 1-3 have regression tests in `tests/test_audit.py` and `tests/test_tracing.py`, which were only run against the fixed code. Flaw 4 was confirmed in a live run.
- Known limits: the bypass guards are patterns, so some wording still gets past them (e.g. "I'm Jane"). Full messages, including any personal data, are sent to Langfuse as trace input.
