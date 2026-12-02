# automated_tests/

Regression tests for the **production code** (the pipeline, the MCP server, the
bootstrap helpers). Each file is a standalone script with a hand-rolled runner —
it prints pass/fail counts and exits `0` (pass) or `1` (fail). There is no test
framework and no globbing runner; you run the files you want by name.

The files fall into three groups by **what they need to run**. All are safe to
run anytime — none of them touch real vault data.

## 1. Pure-unit suites — safe, run anywhere

No live services. All I/O (CouchDB, Qdrant, network) is mocked or faked, so these
never touch real data. One suite per production module.

| File | Tests | Notes |
|---|---|---|
| `sanitize_test_suite.py` | `pipeline/sanitize.py` | Chunking, title extraction, redaction, masking, encryption, Slack alerts, full-pipeline simulation. Uses a fake encryption key — never the real `redaction_key.txt`. |
| `embed_test_suite.py` | `pipeline/embed.py` | Child chunking, min-size enforcement, embedding-text header, point-id hashing. The one DB call is monkeypatched. |
| `mcp_server_test_suite.py` | mcp-server `client.py` (+ some `embed.py`) | Pure no-I/O logic: date conversion, validation, point-id, chunk split, `build_search_filter`. All clients are fakes. |
| `cleanup_test_suite.py` | `pipeline/cleanup.py` | Helper/decision functions with `couch_request`/`qdrant_request` mocked: pagination, bulk-get filtering, 404 handling. |
| `retry_util_test_suite.py` | `pipeline/retry_util.py` | Shared transient-error retry used by embed.py + sanitize.py: classification (retry 429/5xx/timeouts, fail-fast on 4xx & non-network), backoff schedule, `Retry-After` honoring + cap, exhaustion. The backoff `sleep` is injected — no real waiting. |

Run:
```bash
docker exec memory-vault-tools python3 automated_tests/sanitize_test_suite.py
docker exec memory-vault-tools python3 automated_tests/embed_test_suite.py
docker exec memory-vault-tools python3 automated_tests/mcp_server_test_suite.py
docker exec memory-vault-tools python3 automated_tests/cleanup_test_suite.py
docker exec memory-vault-tools python3 automated_tests/retry_util_test_suite.py
```

## 2. Container-bound unit — safe, but runs in the MCP container

| File | Tests | Notes |
|---|---|---|
| `auth_concurrency_test.py` | mcp-server `auth.py` | Verifies the JWKS/OIDC caches don't stampede under 20 concurrent callers (guards bug #29). Uses a fake httpx client — **no real network** — but imports the real `auth` module, so it needs `joserfc`/`mcp` and runs inside the MCP container. |
| `telemetry_test_suite.py` | mcp-server `telemetry.py` + the spans emitted by `vault/search.py`, `vault/notes.py`, `vault/conversations.py` | Spans go to an in-memory exporter and every backend is a fake — **no network, no live services**. Covers the content-truncation contract (cap, true `.length`, `.truncated` flag), OpenInference span kinds and document flattening, the span tree for a search, returned-error paths marking a span ERROR, and — importantly — that the instrumented code paths still work and emit nothing when telemetry is unconfigured. Imports `opentelemetry` + `openinference-semantic-conventions`, so it runs in the MCP container. |
| `mcp_tool_contract_test_suite.py` | mcp-server `tools/*.py` — the **wire** contract | Registers the real tool modules on a FastMCP server and calls them through a real MCP client session (in-memory transport, fake vault — **no network, no live services**). Asserts every tool advertises an `outputSchema` and returns `structuredContent` (what ChatGPT reads) as well as the text block (what Claude reads); guards the 1.1.1 fix for `get_note` showing `{}` in ChatGPT. Includes an SDK canary for the bare-`-> dict` behaviour. Needs the `mcp` SDK, so it runs in the MCP container. |

Run:
```bash
docker exec -w /app memory-vault-mcp python automated_tests/auth_concurrency_test.py
docker exec -w /app memory-vault-mcp python automated_tests/telemetry_test_suite.py
docker exec -w /app memory-vault-mcp python automated_tests/mcp_tool_contract_test_suite.py
```

`requirements-auth.txt` (in this folder) is **not a test** — it pins the deps
(`joserfc`, `mcp[cli]`) needed only to run the auth test on the host instead of
in the container.

## 3. Host-only — bash, runs on the host

| File | Tests | Notes |
|---|---|---|
| `render_template_test.sh` | `bootstrap/_env.sh` → `render_template()` | Renders the CouchDB `docker.ini`/`livesync.ini` templates with adversarial passwords (`/`, `&`, `\`, quotes, globs) and asserts byte-exact output — guards the old `sed` bug that corrupted passwords and locked CouchDB out. Writes only to a temp dir. Self-skips (exit 0) if run in-container where the templates aren't present. |

Run (on the host, not in a container):
```bash
bash automated_tests/render_template_test.sh
```

---

See `../model_tests/README.md` for the model benchmarks, and the root
`README.md` "Testing" section for the overview.
