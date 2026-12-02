# Changelog

Notable changes to memory-vault. Format follows [Keep a Changelog](https://keepachangelog.com/);
this project uses [Semantic Versioning](https://semver.org/).

Versions here are **git tags**. Note that a tag captures *source*, not the built
artifact — see the known issue under 1.0.0 for why that distinction matters.

## [1.1.2] — 2026-12-02

### Fixed
- **The `memory_vault_system` prompt said search returns 3 results; it returns 5.** Four
  places in `prompts.py` now say 5, matching `SEARCH_RESULTS_INITIAL` /
  `SEARCH_RESULTS_MORE`. `diagnostics/search_test.py` also asked for 3 (`TOP_K`); it now
  asks for 5. (Its `0.7` score threshold is unchanged.)
- **`search_notes_more` now says it returns one extra page only.** Its tool description
  and the prompt state that it returns results 6–10, that calling it again with the same
  query returns the same 5, and that a whole note should be read with `get_note`. ChatGPT
  had been calling it repeatedly and getting the same results back — a side effect of
  `get_note` returning `{}` there before 1.1.1. Text only: no change to search logic,
  parameters or response format.

## [1.1.1] — 2026-12-02

### Fixed
- **`get_note`, `update_project_note` and `save_chat_history` returned `{}` in ChatGPT.**
  The three tools were annotated `-> dict`. With a bare `dict`, the MCP SDK advertises no
  `outputSchema` and sends no `structuredContent` — only a JSON text block. Claude reads the
  text block and was unaffected; ChatGPT reads `structuredContent` and showed `{}`, even
  though the server had built and sent the full note (confirmed in the server log: 44,292
  chars returned for a call ChatGPT displayed as `{}`). The annotations are now
  `-> dict[str, Any]`, which makes the SDK emit both. The text block is unchanged, so
  Claude sees exactly what it saw before. The other three tools (`list[dict]`) already
  emitted structured output.
  - `get_note`'s "not sanitized yet" / integrity paths still *return* `{"error": ...}`
    rather than raising; that object now arrives as structured data too, not as `{}`.

### Added
- `automated_tests/mcp_tool_contract_test_suite.py` — 42 protocol-level assertions. It
  registers the real tool modules on a FastMCP server and calls them through a real MCP
  client session (in-memory transport, fake vault, no live services), checking that every
  tool advertises an `outputSchema`, returns `structuredContent` equal to the vault result,
  still returns the text block, surfaces raised errors as `isError`, and round-trips a
  ~45 KB note intact. Includes an SDK canary that fails if a bare `-> dict` ever starts
  producing structured output, so a future SDK change can't silently alter this contract.
  The existing suites call the vault functions as plain Python, so none of them could see
  what goes over the wire. Fails 12 checks against 1.1.0; passes 42/42 on 1.1.1.

## [1.1.0] — 2026-08-26

### Added
- **Optional OpenTelemetry tracing for the MCP server**, annotated with OpenInference
  semantic conventions so an LLM trace viewer (e.g. Arize Phoenix) renders retrieval as
  retrieval — embedding step, retriever step, documents with scores — while a generic
  backend (Tempo/Jaeger) gets ordinary spans for latency work.
  - **Off by default.** `OTEL_EXPORTER_OTLP_ENDPOINT` is the only switch; unset, no provider
    is configured and no spans are produced.
  - Span tree per search: `search_notes` (CHAIN) → `embed_query` (EMBEDDING),
    `retrieve` (RETRIEVER), `fetch_parents` (CHAIN). `get_note`,
    `list_notes_by_metadata`, `update_project_note` and `save_chat_history` each get a
    TOOL span. `httpx` is auto-instrumented, so every CouchDB / Qdrant / embedding-provider
    call appears as its own child span.
  - Content is recorded but capped at `MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS` (default 4000 —
    one parent chunk); every capped attribute carries a `.length` with the TRUE size and a
    `.truncated` flag. A cap of `0` gives metadata-only mode (ids, scores, timings, no text).
  - Embedding vectors are never recorded (dimensionality only). Token counts are
    deliberately not captured — this server never generates, so the only measurable count is
    a handful of tokens per query embed. `memory_vault.returned_chars` records the character
    volume a search injects into the assistant's context instead.
  - **The nightly pipeline is deliberately NOT instrumented.** It is the only component that
    handles pre-redaction note text and the raw output of the PII scan; neither should reach
    a trace store.
- `automated_tests/telemetry_test_suite.py` — 87 assertions over an in-memory span exporter
  with fake backends (no network, no live services). Runs in the MCP container.
- `CHANGELOG.md` (this file).

### Changed — operational, read before upgrading
- **Images are now version-tagged instead of `:latest`.** `docker-compose.yaml` references
  `memory_vault_mcp:${MEMORY_VAULT_VERSION:-1.1.0}` (same for the tools image), and
  `pull_policy: build` was removed so `up` no longer rebuilds implicitly. Set
  `MEMORY_VAULT_VERSION` in `.env`, build deliberately with `docker compose build`, then
  `docker compose up -d`. Rolling back becomes a one-line `.env` change plus `up -d`, with
  no rebuild — provided the older image still exists locally, so tag it before you replace it:
  `docker tag memory_vault_mcp:latest memory_vault_mcp:1.0.0`.
- **Every dependency is now capped at the next major** (`pyproject.toml`,
  `automated_tests/requirements*.txt`, `diagnostics/requirements.txt`). One deliberate
  exception: `cryptography` in `pipeline/requirements.txt` stays uncapped, because freezing a
  security library on an old major to avoid a hypothetical break is the worse trade — the
  reasoning is recorded in that file.
- `diagnostics/mcp_diagnostic_test.py` now reads `SEARCH_RESULTS_INITIAL` /
  `SEARCH_RESULTS_MORE` instead of asserting a hard-coded ceiling of 3, which had been failing
  against the configured default of 5.

### Fixed
- **Pinned `mcp[cli]` to `<2`.** See the known issue under 1.0.0 — without this, a fresh
  `docker compose build` produces an image that crashes on startup.

### Changed
- Version bumped to 1.1.0. `service.version` on traces is read from the installed package
  metadata, so it cannot drift from the released version.
- The tools image now also receives `mcp-server/src/telemetry.py` and its two import-time
  dependencies, because `mcp_server_test_suite.py` imports `vault/notes.py`, which imports it.
  Nothing in the tools container emits telemetry.

## [1.0.0] — 2026-08-25

First tagged release. Tags commit `665a6bb`, which is the state that had been running in
production since 2026-07-24.

Self-hosted, private semantic memory over Obsidian notes: Obsidian → Self-hosted LiveSync →
CouchDB → nightly sanitize/embed/cleanup pipeline → Qdrant → MCP server (6 tools) for an AI
assistant.

### Known issue — this tag cannot be rebuilt as-is

`v1.0.0` declares `mcp[cli]>=1.12.0` with no upper bound. The MCP SDK has since released
2.x, which renamed `FastMCP` to `MCPServer`. Building this tag today therefore resolves
`mcp` 2.x and produces an image that fails at startup with:

```
ModuleNotFoundError: No module named 'mcp.server.fastmcp'
```

Nothing in the repository changed — the dependency did. The image built from this source
before that release (running `mcp` 1.28.1) works correctly and is unaffected.

The tag is left as-is, because a released tag is a record of what shipped and rewriting it
would mean the same name yielding different code. The fix is forward, in 1.1.0.

**Practical consequence:** a git tag is not a rollback path here. Keep the *built image*
tagged with its version (`memory_vault_mcp:1.0.0`) — that artifact is the only reproducible
copy of a known-good 1.0.0.
