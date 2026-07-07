#!/usr/bin/env python3
"""
mcp_server_test_suite.py
-------------------------
Standalone test suite for the pure-logic functions in embed.py and
client.py that don't require a live CouchDB, Qdrant, or Ollama instance.

Scope, deliberately narrow: this suite tests functions with no I/O —
date conversion, validation, point-ID hashing, text formatting, chunk
splitting. It does NOT attempt to mock httpx/async HTTP calls to fake a
live server, since that kind of deep mocking is easy to get subtly
wrong (a mock that overrides too much ends up testing the mock instead
of the real code — this happened twice during manual testing this
session before being caught). Anything that genuinely requires a live
Qdrant/CouchDB connection (qdrant_search's actual network call, the
embed/upsert pipeline end-to-end, get_note/list_notes_by_metadata's
CouchDB queries) is NOT covered here and should be verified against a
real or carefully-scoped integration environment instead, not papered
over with a fake one in this file.

Usage (from the repo root):
    python3 automated_tests/mcp_server_test_suite.py
    # or in the tools container:
    docker exec memory-vault-tools python3 automated_tests/mcp_server_test_suite.py

Sections:
    A  to_qdrant_datetime — date conversion for Qdrant range filtering
    B  _validate_qdrant_datetime — pre-flight validation in client.py
    C  make_point_id — stable Qdrant point ID hashing
    D  make_embedding_text — metadata header formatting
    E  recursive_split / enforce_minimum / split_into_children (embed.py's copy)
    F  list_notes_by_metadata limit handling (limit<=0 early return, no DB call)
"""

import sys
import os
import datetime

# ---------------------------------------------------------------------------
# Import embed.py — embed.py reads config from os.environ (12-factor),
# not from a .env file, so it imports cleanly inside the tools container
# as long as env vars are set via env_file in docker-compose.
# embed.py and client.py live in ../pipeline and ../mcp-server/src/vault
# respectively, relative to this file (automated_tests/).
# ---------------------------------------------------------------------------
_pipeline_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pipeline")
_vault_dir    = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcp-server", "src", "vault")

sys.path.insert(0, _pipeline_dir)
import embed

# client.py's VaultClient reads env vars only inside __init__, not at
# module level, so _validate_qdrant_datetime can be imported directly
# without needing real Qdrant/CouchDB credentials at all.
sys.path.insert(0, _vault_dir)
import client as client_module
_validate_qdrant_datetime = client_module._validate_qdrant_datetime

# chunking.py has no relative imports (only xxhash), so it imports directly
# with _vault_dir on the path — the shared chunk-id/split/GC helpers used by
# both conversations.py and notes.py.
import chunking
make_chunk_id      = chunking.make_chunk_id
split_chunks       = chunking.split_chunks
chunks_to_tombstone = chunking.chunks_to_tombstone

# ============================================================
# Test harness — same pattern as sanitize_test_suite.py
# ============================================================
passed         = 0
failed         = 0
section_passed = 0
section_failed = 0

def section(name):
    global section_passed, section_failed
    print()
    print("=" * 65)
    print(f"  {name}")
    print("=" * 65)
    section_passed = 0
    section_failed = 0

def check(name, condition, detail=""):
    global passed, failed, section_passed, section_failed
    if condition:
        print(f"  ✓ {name}")
        passed += 1
        section_passed += 1
    else:
        print(f"  ✗ FAIL: {name}{(' — ' + detail) if detail else ''}")
        failed += 1
        section_failed += 1

def info(msg):
    print(f"    → {msg}")

def section_summary():
    print(f"  {'─' * 55}")
    status = "✓ all passed" if section_failed == 0 else f"✗ {section_failed} failed"
    print(f"  Section: {section_passed} passed, {section_failed} failed  {status}")

# ============================================================
# SECTION A: to_qdrant_datetime
# ============================================================
section("A: to_qdrant_datetime — date conversion for Qdrant range filtering")

check("Valid date converts to midnight UTC RFC3339",
      embed.to_qdrant_datetime("2026-06-14") == "2026-06-14T00:00:00Z")
check("'unknown' (format_date's fallback) returns None",
      embed.to_qdrant_datetime("unknown") is None)
check("Empty string returns None",
      embed.to_qdrant_datetime("") is None)
check("None input returns None",
      embed.to_qdrant_datetime(None) is None)
check("Garbage string returns None",
      embed.to_qdrant_datetime("garbage") is None)
check("Wrong separator (slashes) returns None",
      embed.to_qdrant_datetime("2026/06/14") is None)
check("US field order (MM-DD-YYYY) returns None",
      embed.to_qdrant_datetime("06-14-2026") is None)
check("Trailing whitespace returns None (not silently stripped)",
      embed.to_qdrant_datetime("2026-06-14 ") is None)
check("Leading whitespace returns None",
      embed.to_qdrant_datetime(" 2026-06-14") is None)
check("Non-padded month/day still parses correctly (e.g. 2026-6-14)",
      embed.to_qdrant_datetime("2026-6-14") == "2026-06-14T00:00:00Z")

# Full RFC3339 input — the new format_date output (#15). The dual-format
# reader must accept it AND preserve the time-of-day, not flatten to midnight.
check("Full RFC3339 input preserved exactly (time-of-day kept, #15)",
      embed.to_qdrant_datetime("2026-06-14T13:45:30Z") == "2026-06-14T13:45:30Z")
check("Legacy date-only input still normalizes to midnight (back-compat)",
      embed.to_qdrant_datetime("2026-06-14") == "2026-06-14T00:00:00Z")
check("Full RFC3339 with bad time component returns None (still strict)",
      embed.to_qdrant_datetime("2026-06-14T99:99:99Z") is None)
check("Full RFC3339 missing trailing Z returns None (still strict)",
      embed.to_qdrant_datetime("2026-06-14T13:45:30") is None)

# resolve_qdrant_datetime — #16 fallback chain: own date → sanitized_at → now.
_EMBED_NOW = "2026-06-24T12:00:00Z"
check("resolve: present ctime wins over fallbacks",
      embed.resolve_qdrant_datetime("2026-06-14T13:45:30Z", "2026-06-01T00:00:00.5+00:00", _EMBED_NOW)
      == "2026-06-14T13:45:30Z")
check("resolve: missing date falls back to sanitized_at (isoformat parsed leniently)",
      embed.resolve_qdrant_datetime("unknown", "2026-06-01T08:30:00.123456+00:00", _EMBED_NOW)
      == "2026-06-01T08:30:00Z")
check("resolve: missing date and sanitized_at falls back to embed-time now",
      embed.resolve_qdrant_datetime("unknown", "unknown", _EMBED_NOW) == _EMBED_NOW)
check("resolve: never returns None — note always reachable by date filter (#16)",
      embed.resolve_qdrant_datetime(None, None, _EMBED_NOW) == _EMBED_NOW)

# Leap year handling
check("Valid leap day (2024-02-29, 2024 IS a leap year) converts correctly",
      embed.to_qdrant_datetime("2024-02-29") == "2024-02-29T00:00:00Z")
check("Invalid leap day (2026-02-29, 2026 is NOT a leap year) returns None",
      embed.to_qdrant_datetime("2026-02-29") is None)

# Year zero-padding regression — the real bug found and fixed this session.
# strftime's %Y is platform-dependent for years under 1000; this function
# must build the output string manually to guarantee exactly 4 digits.
for year_str, label in [
    ("0001-01-01", "year 1"),
    ("0099-05-12", "year 99"),
    ("0999-05-12", "year 999"),
    ("9999-12-31", "year 9999, far future"),
]:
    result = embed.to_qdrant_datetime(year_str)
    check(f"Year padding regression — {label} ({year_str}) produces a valid 20-char RFC3339 string",
          result is not None and len(result) == 20,
          f"got {result!r}")
    if result:
        check(f"Year padding regression — {label} starts with exactly 4 digits before the first dash",
              result[:4].isdigit() and result[4] == "-",
              f"got {result!r}")

# Semantically invalid dates within the right shape
check("Invalid month (13) returns None",
      embed.to_qdrant_datetime("2026-13-15") is None)
check("Invalid day (45) returns None",
      embed.to_qdrant_datetime("2026-06-45") is None)

section_summary()

# ============================================================
# SECTION B: _validate_qdrant_datetime
# ============================================================
section("B: _validate_qdrant_datetime — pre-flight validation before Qdrant")

def raises_value_error(value, param_name="ctime_from"):
    """Returns the exception message if ValueError was raised, else None."""
    try:
        _validate_qdrant_datetime(value, param_name)
        return None
    except ValueError as e:
        return str(e)

check("Valid RFC3339 datetime passes (no exception)",
      raises_value_error("2026-06-15T00:00:00Z") is None)
check("Literal phrase 'last week' raises ValueError",
      raises_value_error("last week") is not None)
check("Empty string raises ValueError",
      raises_value_error("") is not None)
check("Bare date without time component raises ValueError",
      raises_value_error("2026-06-15") is not None)
check("Complete garbage raises ValueError",
      raises_value_error("not-a-date") is not None)
check("Right shape, invalid month/day (2026-13-45) raises ValueError",
      raises_value_error("2026-13-45T00:00:00Z") is not None)
check("Non-string input (e.g. an int) raises ValueError, not a different exception type",
      raises_value_error(20260615) is not None)

msg = raises_value_error("last week", "mtime_to")
check("Error message names the specific parameter that failed",
      "mtime_to" in msg, msg)
check("Error message shows the expected format as a concrete example",
      "2026-06-15T00:00:00Z" in msg, msg)
check("Error message explicitly calls out the phrase-vs-date confusion",
      "last week" in msg or "phrase" in msg.lower(), msg)

section_summary()

# ============================================================
# SECTION C: make_point_id
# ============================================================
section("C: make_point_id — stable Qdrant point ID hashing")

id1 = embed.make_point_id("my-vault", "note.md", 0, 0)
id2 = embed.make_point_id("my-vault", "note.md", 0, 0)
check("Same inputs always produce the same point ID (deterministic)",
      id1 == id2)

id3 = embed.make_point_id("my-vault", "note.md", 0, 1)
check("Different child_index produces a different point ID",
      id1 != id3)

id4 = embed.make_point_id("my-vault", "note.md", 1, 0)
check("Different parent_index produces a different point ID",
      id1 != id4)

id5 = embed.make_point_id("llm-memory", "note.md", 0, 0)
check("Different vault produces a different point ID",
      id1 != id5)

check("Point ID is a non-negative integer within Qdrant's safe range",
      isinstance(id1, int) and 0 <= id1 < 2**53)

section_summary()

# ============================================================
# SECTION D: make_embedding_text
# ============================================================
section("D: make_embedding_text — metadata header formatting")

text = embed.make_embedding_text("Some content.", "2026-06-14", "2026-06-20", "My Note", "personal/note.md")
check("Header uses the CLEAN date format, not the RFC3339 datetime form — "
      "confirmed deliberate design choice: this text is read by the "
      "embedding model as natural-language context, never parsed by "
      "Qdrant, so the plain date is more useful here than the redundant "
      "T00:00:00Z suffix used in the structured payload field",
      "2026-06-14 (created)" in text and "T00:00:00Z" not in text,
      text)
check("Header includes the title and doc_id",
      "My Note" in text and "personal/note.md" in text)
check("Child content appears after the header, separated by a blank line",
      text.endswith("Some content.") and "\n\n" in text)

# L5e: full RFC3339 datetime inputs are trimmed to date-only in the header.
_text_dt = embed.make_embedding_text("c", "2026-06-12T12:44:38Z", "2026-06-20T09:00:00Z", "N", "d.md")
check("L5e: header trims a full datetime ctime/mtime to date-only",
      "2026-06-12 (created)" in _text_dt and "2026-06-20 (modified)" in _text_dt
      and "T12:44:38Z" not in _text_dt, _text_dt)

section_summary()

# ============================================================
# SECTION E: split_into_children (embed.py) via the SHARED text_split splitter
# (embed.py and sanitize.py now share one implementation; children behave like
#  parents — soft size limit, overlap always present, clean min-size merges).
# ============================================================
section("E: Child chunking — shared splitter via embed.split_into_children")

check("Empty string → 0 children",
      len(embed.split_into_children("")) == 0)
check("Short content → 1 child",
      len(embed.split_into_children("Short note.")) == 1)

long_content = ("This is a sentence about meetings and infrastructure. " * 60)
children = embed.split_into_children(long_content)
check("Long content → multiple children",
      len(children) > 1)
# 800 is a SOFT limit now (overlap always prepended), so children may exceed it;
# the real invariants are the embedding limit and the min-size floor.
check("All children within embedding limit (32k)",
      all(len(c) <= 32000 for c in children))
check("No child under min_size except a lone child",
      len(children) <= 1 or all(len(c) >= embed.CHUNK_CHILD_MIN_SIZE for c in children),
      f"sizes: {[len(c) for c in children]}")

section_summary()

# ============================================================
# SECTION F: list_notes_by_metadata limit handling — no DB call for limit<=0
# ============================================================
section("F: list_notes_by_metadata — limit<=0 returns before any DB call")

# Import notes.py as a real submodule of the vault package (not via
# spec_from_file_location directly on the file, which fails — notes.py
# uses "from .client import VaultClient", a relative import that only
# works when the module is loaded as part of its actual package).
_mcp_src_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcp-server", "src")
if os.path.exists(os.path.join(_mcp_src_dir, "vault", "notes.py")):
    sys.path.insert(0, _mcp_src_dir)
    from vault import notes as notes_module

    import asyncio

    class _FakeClientNoDBCall:
        """
        Records whether couch_find_all was ever called. If
        list_notes_by_metadata's limit<=0 guard works correctly, this should
        NEVER be invoked for a limit of 0 or negative. (list_notes_by_metadata
        now pages via couch_find_all rather than a single couch_find.)
        """
        def __init__(self):
            self.pipeline_db = "pipeline-state"
            self.couch_find_all_called = False

        async def couch_find_all(self, db, selector, fields=None, page_size=2000, vault=False):
            self.couch_find_all_called = True
            return []

    async def _run_limit_checks():
        client = _FakeClientNoDBCall()
        result = await notes_module.list_notes_by_metadata(client, "my-vault", limit=0)
        check("limit=0 returns an empty list", result == [])
        check("limit=0 never calls couch_find_all (no wasted/ambiguous DB query)",
              not client.couch_find_all_called)

        client2 = _FakeClientNoDBCall()
        result2 = await notes_module.list_notes_by_metadata(client2, "my-vault", limit=-10)
        check("Negative limit also returns an empty list", result2 == [])
        check("Negative limit also never calls couch_find_all",
              not client2.couch_find_all_called)

        client3 = _FakeClientNoDBCall()
        result3 = await notes_module.list_notes_by_metadata(client3, "my-vault", limit=5)
        check("Positive limit DOES call couch_find_all (confirms the guard is specific to <=0, not all calls)",
              client3.couch_find_all_called)

    asyncio.run(_run_limit_checks())
else:
    check("Section F: vault/notes.py found at expected path",
          False,
          f"not found under {_mcp_src_dir} — layout may have changed")

section_summary()

# ============================================================
# SECTION G: chunking — shared make_chunk_id / split_chunks
# ============================================================
section("G: chunking.make_chunk_id / split_chunks — shared by both write paths")

# make_chunk_id: format, determinism, content-addressing
cid = make_chunk_id("hello world")
check("make_chunk_id has 'h:' prefix", cid.startswith("h:"))
check("make_chunk_id is 'h:' + 13 chars (15 total)", len(cid) == 15, f"got {cid!r} len {len(cid)}")
check("make_chunk_id body is base36 (0-9a-z)",
      all(c in "0123456789abcdefghijklmnopqrstuvwxyz" for c in cid[2:]))
check("make_chunk_id deterministic — same content, same id",
      make_chunk_id("hello world") == make_chunk_id("hello world"))
check("make_chunk_id content-addressed — different content, different id",
      make_chunk_id("hello world") != make_chunk_id("hello world!"))
# Freeze the algorithm: an independent reimplementation must agree for every
# input. If make_chunk_id ever drifts, content-addressing breaks and every
# existing chunk id changes — this catches that.
def _ref_chunk_id(content):
    import xxhash
    h = xxhash.xxh64(content.encode()).intdigest()
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    r = ""
    while h:
        h, m = divmod(h, 36)
        r = chars[m] + r
    return f"h:{r.zfill(13)[:13]}"
check("make_chunk_id matches the frozen reference algorithm",
      all(make_chunk_id(s) == _ref_chunk_id(s)
          for s in ["", "hello", "a" * 5000, "José 😀 \n tab\t"]))

# split_chunks: sizes, UTF-8 safety, multi-chunk
import chunking as _chk
SZ = _chk.CHUNK_SIZE
check("split_chunks: empty string -> one empty leaf (never zero leaves)",
      split_chunks("") == [""])
small = "a" * 100
check("split_chunks: small content -> single chunk", split_chunks(small) == [small])
exact = "a" * SZ
check("split_chunks: exactly CHUNK_SIZE -> single chunk", len(split_chunks(exact)) == 1)
big = "a" * (SZ * 2 + 500)
big_parts = split_chunks(big)
check("split_chunks: >2x CHUNK_SIZE -> 3 chunks", len(big_parts) == 3, f"got {len(big_parts)}")
check("split_chunks: reassembles to the original exactly", "".join(big_parts) == big)
check("split_chunks: every chunk within CHUNK_SIZE bytes",
      all(len(c.encode("utf-8")) <= SZ for c in big_parts))
# UTF-8 boundary: a 4-byte emoji straddling the cut must not be split mid-character
emoji_doc = ("x" * (SZ - 2)) + ("😀" * 50)   # 😀 is 4 bytes; first one straddles SZ
ep = split_chunks(emoji_doc)
check("split_chunks: never splits a multi-byte char (all chunks decode)",
      "".join(ep) == emoji_doc and all(isinstance(c, str) for c in ep))

section_summary()

# ============================================================
# SECTION H: chunks_to_tombstone — reference-counted GC decision
# ============================================================
section("H: chunks_to_tombstone — never deletes a shared chunk (the safety property)")

# THE critical case: a chunk that fell out of this note but is still
# referenced by another note must NOT be deleted.
check("shared chunk SURVIVES — in old, not in new, but referenced elsewhere",
      chunks_to_tombstone(["c1", "c2"], ["c1"], {"c2", "c3"}) == [])
# A true orphan: fell out AND referenced by no one -> delete.
check("true orphan DELETED — in old, not in new, not referenced",
      chunks_to_tombstone(["c1", "c2"], ["c1"], {"c1"}) == ["c2"])
check("unchanged chunk kept — still in new children",
      chunks_to_tombstone(["c1", "c2"], ["c1", "c2"], set()) == [])
check("all replaced, none referenced -> all old deleted",
      chunks_to_tombstone(["c1", "c2"], ["c3"], set()) == ["c1", "c2"])
check("all replaced but all still referenced -> none deleted",
      chunks_to_tombstone(["c1", "c2"], ["c3"], {"c1", "c2"}) == [])
check("mixed: one orphan deleted, one shared survives",
      chunks_to_tombstone(["c1", "c2", "c3"], ["c1"], {"c3"}) == ["c2"])
check("empty existing children -> nothing to delete",
      chunks_to_tombstone([], ["c1"], set()) == [])
check("new == old -> nothing to delete (idempotent re-save)",
      chunks_to_tombstone(["c1", "c2"], ["c1", "c2"], {"c1", "c2"}) == [])
check("output preserves existing_children order",
      chunks_to_tombstone(["c3", "c1", "c2"], [], set()) == ["c3", "c1", "c2"])
check("duplicate in existing_children not returned twice",
      chunks_to_tombstone(["c1", "c1"], [], set()) == ["c1"])
check("referenced takes precedence over a duplicate",
      chunks_to_tombstone(["c1", "c1"], [], {"c1"}) == [])

section_summary()

# ============================================================
# SECTION I: split_chunks — brutal boundary & UTF-8 property tests
# ============================================================
section("I: split_chunks — boundary, multi-byte, and random reassembly properties")

import math, random
SZ = chunking.CHUNK_SIZE

# Reassembly identity + size ceiling + exact count across boundary sizes.
boundary_sizes = [0, 1, 2, SZ - 2, SZ - 1, SZ, SZ + 1, SZ + 2,
                  2 * SZ - 1, 2 * SZ, 2 * SZ + 1, 3 * SZ + 7, 10 * SZ + 123]
ok_re = ok_sz = ok_ct = True
for n in boundary_sizes:
    s = "a" * n                       # ascii: 1 byte == 1 char, boundaries exact
    parts = split_chunks(s)
    if "".join(parts) != s:
        ok_re = False
    if any(len(p.encode("utf-8")) > SZ for p in parts):
        ok_sz = False
    expected = max(1, math.ceil(n / SZ)) if n > 0 else 1
    if len(parts) != expected:
        ok_ct = False
check("reassembly identity across all boundary sizes", ok_re)
check("every chunk within CHUNK_SIZE bytes across boundary sizes", ok_sz)
check("chunk count == ceil(bytes/CHUNK_SIZE) for ascii", ok_ct)

# A 4-byte char placed at EVERY offset spanning the boundary must never be split.
ok_mb = True
try:
    for off in range(SZ - 4, SZ + 1):
        s = ("a" * off) + "😀" + ("b" * 10)   # emoji straddles SZ for off in [SZ-3..SZ-1]
        parts = split_chunks(s)               # decode() inside would RAISE on a mid-char cut
        if "".join(parts) != s or any(len(p.encode("utf-8")) > SZ for p in parts):
            ok_mb = False
            break
except Exception as e:
    ok_mb = False
    info(f"split raised on a boundary multi-byte char: {e}")
check("4-byte char never split at any boundary offset (no broken UTF-8)", ok_mb)

# Randomized: mixed 1/2/4-byte chars + whitespace, random sizes up to 2.5x.
random.seed(20260625)
alphabet = list("aé本😀 \n\t")
ok_rand = True
for _ in range(60):
    n = random.randint(0, int(2.5 * SZ))
    s = "".join(random.choices(alphabet, k=n))
    try:
        parts = split_chunks(s)
        if "".join(parts) != s or any(len(p.encode("utf-8")) > SZ for p in parts):
            ok_rand = False
            break
    except Exception:
        ok_rand = False
        break
check("60 random unicode docs reassemble identically, all chunks within size", ok_rand)

# Chunk ids over a batch of distinct contents are themselves distinct.
ids = {make_chunk_id(f"distinct content number {i}") for i in range(2000)}
check("make_chunk_id: 2000 distinct contents -> 2000 distinct ids (no trivial collisions)",
      len(ids) == 2000, f"got {len(ids)}")

section_summary()

# ============================================================
# SECTION H: list_notes_by_metadata — path matching (#2/#3)
# ============================================================
# Fakes couch_find (same approach as Section F) to exercise the matching /
# dedup logic against canned parent_chunk docs. Proves path_prefix now matches
# the real `path` field (Obsidian casing, case-insensitive), the old `title`
# false-positive is gone, results carry both `path` and `title`, and docs that
# predate the `path` field still match via the doc_id fallback.
section("H: list_notes_by_metadata — path matching, no title false-positives")

_mcp_src_dir_h = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcp-server", "src")
if os.path.exists(os.path.join(_mcp_src_dir_h, "vault", "notes.py")):
    sys.path.insert(0, _mcp_src_dir_h)
    from vault import notes as notes_module_h
    import asyncio

    class _FakeClientDocs:
        def __init__(self, docs):
            self.pipeline_db = "pipeline-state"
            self._docs = docs
        async def couch_find_all(self, db, selector, fields=None, page_size=2000, vault=False):
            return list(self._docs)

    # Two daily/widget notes whose human `title` is "13B" but whose real paths
    # live under different folders, plus an unrelated note, plus one legacy doc
    # with NO `path` field (pre-#2 backfill).
    docs_h = [
        {"doc_id": "personal/daily/2026/06/13b.md", "path": "Personal/Daily/2026/06/13B.md",
         "title": "13B", "vault": "my-vault", "parent_index": 0, "total_parents": 2},
        {"doc_id": "personal/daily/2026/06/13b.md", "path": "Personal/Daily/2026/06/13B.md",
         "title": "13B", "vault": "my-vault", "parent_index": 1, "total_parents": 2},
        {"doc_id": "projects/13b-widget.md", "path": "Projects/13B-Widget.md",
         "title": "13B Widget", "vault": "my-vault", "parent_index": 0, "total_parents": 1},
        {"doc_id": "work/legacy.md",  # legacy: no `path` field at all
         "title": "Legacy", "vault": "my-vault", "parent_index": 0, "total_parents": 1},
    ]

    async def _run_path_checks():
        c = _FakeClientDocs(docs_h)

        # No prefix → all unique notes (deduped by doc_id: 3 distinct doc_ids)
        alln = await notes_module_h.list_notes_by_metadata(c, "my-vault", limit=50)
        check("no prefix → deduped to unique notes (3)", len(alln) == 3, f"got {len(alln)}")

        # Result shape carries both path and title, path is real Obsidian casing
        by_id = {n["doc_id"]: n for n in alln}
        daily = by_id.get("personal/daily/2026/06/13b.md", {})
        check("result has real-casing `path`", daily.get("path") == "Personal/Daily/2026/06/13B.md",
              f"got {daily.get('path')!r}")
        check("result also keeps human `title`", daily.get("title") == "13B",
              f"got {daily.get('title')!r}")

        # Case-insensitive prefix match against path
        r = await notes_module_h.list_notes_by_metadata(c, "my-vault", path_prefix="Personal/Daily", limit=50)
        check("prefix 'Personal/Daily' → matches the daily note", len(r) == 1 and r[0]["doc_id"] == "personal/daily/2026/06/13b.md",
              f"got {[x['doc_id'] for x in r]}")
        r = await notes_module_h.list_notes_by_metadata(c, "my-vault", path_prefix="personal/daily", limit=50)
        check("prefix lowercase 'personal/daily' → same match (case-insensitive)", len(r) == 1,
              f"got {len(r)}")

        # #3 REGRESSION: a "13B" prefix used to match the TITLE "13B" → false
        # positives. With path-matching it matches NO path/doc_id prefix → 0.
        r = await notes_module_h.list_notes_by_metadata(c, "my-vault", path_prefix="13B", limit=50)
        check("prefix '13B' → 0 results (no title false-positive)", len(r) == 0,
              f"got {[x['doc_id'] for x in r]}")

        # Folder match returns only that folder's notes
        r = await notes_module_h.list_notes_by_metadata(c, "my-vault", path_prefix="Projects", limit=50)
        check("prefix 'Projects' → only the widget note", len(r) == 1 and r[0]["doc_id"] == "projects/13b-widget.md",
              f"got {[x['doc_id'] for x in r]}")

        # Legacy doc with no `path`: matches via doc_id fallback, path falls back to doc_id
        r = await notes_module_h.list_notes_by_metadata(c, "my-vault", path_prefix="work", limit=50)
        check("legacy doc (no path) still matches via doc_id fallback", len(r) == 1 and r[0]["doc_id"] == "work/legacy.md",
              f"got {[x['doc_id'] for x in r]}")
        check("legacy doc path falls back to doc_id", r and r[0]["path"] == "work/legacy.md",
              f"got {r[0]['path'] if r else None!r}")

    asyncio.run(_run_path_checks())
else:
    check("Section H: vault/notes.py found", False, f"not found under {_mcp_src_dir_h}")

section_summary()

# ============================================================
# SECTION I: get_note integrity check (#14) + referenced_chunk_ids (#7)
# ============================================================
section("I: get_note integrity (#14) + referenced_chunk_ids paginated scan (#7)")

_mcp_src_dir_i = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcp-server", "src")
if os.path.exists(os.path.join(_mcp_src_dir_i, "vault", "notes.py")):
    sys.path.insert(0, _mcp_src_dir_i)
    from vault import notes as notes_module_i
    import asyncio

    # ---- #14: get_note integrity check ----
    class _FakeGN:
        def __init__(self, docs):
            self.pipeline_db = "pipeline-state"
            self._docs = docs
        async def couch_find(self, db, selector, limit=1000):
            return list(self._docs)

    async def _run_getnote():
        # complete note → content joined in parent_index order, no error
        good = [
            {"doc_id": "d", "parent_index": 1, "total_parents": 2, "content": "B", "path": "D.md", "title": "D", "vault": "v"},
            {"doc_id": "d", "parent_index": 0, "total_parents": 2, "content": "A", "path": "D.md", "title": "D", "vault": "v"},
        ]
        r = await notes_module_i.get_note(_FakeGN(good), "d")
        check("#14: complete note → no error, content in index order", r.get("content") == "AB" and "error" not in r,
              f"got {r}")

        # missing parent_index → malformed error (NOT a confusing 'missing index' on None)
        r = await notes_module_i.get_note(_FakeGN([{"doc_id": "d", "total_parents": 1, "content": "A"}]), "d")
        check("#14: missing parent_index → explicit 'malformed' error",
              "error" in r and "malformed" in r["error"], f"got {r}")

        # gap (0 and 2 of 3) → incomplete, names the missing index
        gap = [{"doc_id": "d", "parent_index": 0, "total_parents": 3, "content": "A"},
               {"doc_id": "d", "parent_index": 2, "total_parents": 3, "content": "C"}]
        r = await notes_module_i.get_note(_FakeGN(gap), "d")
        check("#14: gap → incomplete error names missing [1]",
              "error" in r and "missing [1]" in r["error"], f"got {r}")

        # duplicate parent_index → flagged (old code could collapse two 0s and false-pass/garble)
        dup = [{"doc_id": "d", "parent_index": 0, "total_parents": 2, "content": "A"},
               {"doc_id": "d", "parent_index": 0, "total_parents": 2, "content": "A2"}]
        r = await notes_module_i.get_note(_FakeGN(dup), "d")
        check("#14: duplicate parent_index → flagged as duplicate",
              "error" in r and "duplicate" in r["error"], f"got {r}")

        # ---- overlap_prefix_len stripping — byte-perfect reassembly ----
        # Parent 1's stored content begins with the last chars of parent 0 (the
        # overlap prefix, written by sanitize.py). get_note strips exactly
        # overlap_prefix_len so the note reassembles without duplicating overlap.
        ov = [
            {"doc_id": "d", "parent_index": 0, "total_parents": 2,
             "content": "Hello world foo bar", "overlap_prefix_len": 0,
             "path": "D.md", "title": "D", "vault": "v"},
            {"doc_id": "d", "parent_index": 1, "total_parents": 2,
             "content": "foo bar\n\nbaz qux", "overlap_prefix_len": len("foo bar"),
             "path": "D.md", "title": "D", "vault": "v"},
        ]
        r = await notes_module_i.get_note(_FakeGN(ov), "d")
        check("overlap: leading overlap stripped → no duplication",
              r.get("content") == "Hello world foo bar\n\nbaz qux",
              f"got {r.get('content')!r}")

        # exactness gate: an overlap_prefix_len whose bytes DON'T match the
        # previous parent's tail must NOT be stripped (protects real content on
        # a corrupt/mislabeled field).
        bad = [
            {"doc_id": "d", "parent_index": 0, "total_parents": 2, "content": "AAAAA", "overlap_prefix_len": 0},
            {"doc_id": "d", "parent_index": 1, "total_parents": 2, "content": "ZZfoo", "overlap_prefix_len": 2},
        ]
        r = await notes_module_i.get_note(_FakeGN(bad), "d")
        check("overlap: mismatched overlap_prefix_len → NOT stripped (exactness gate, no data loss)",
              r.get("content") == "AAAAAZZfoo", f"got {r.get('content')!r}")

        # legacy parents (field absent) → treated as 0, plain concat (today's
        # behavior) even when the second parent happens to start with the first's
        # tail — never strip without the explicit recorded length.
        legacy = [
            {"doc_id": "d", "parent_index": 0, "total_parents": 2, "content": "AAAAA"},
            {"doc_id": "d", "parent_index": 1, "total_parents": 2, "content": "AAAAABBB"},
        ]
        r = await notes_module_i.get_note(_FakeGN(legacy), "d")
        check("overlap: legacy parent (no field) → no strip (safe fallback)",
              r.get("content") == "AAAAAAAAAABBB", f"got {r.get('content')!r}")

        # out-of-range overlap_prefix_len (> content length) → guarded, not stripped
        oor = [
            {"doc_id": "d", "parent_index": 0, "total_parents": 2, "content": "AAAAA"},
            {"doc_id": "d", "parent_index": 1, "total_parents": 2, "content": "xy", "overlap_prefix_len": 999},
        ]
        r = await notes_module_i.get_note(_FakeGN(oor), "d")
        check("overlap: out-of-range overlap_prefix_len → guarded (no crash, no strip)",
              r.get("content") == "AAAAAxy", f"got {r.get('content')!r}")

        # three-parent chain, each boundary strips exactly its own overlap
        chain = [
            {"doc_id": "d", "parent_index": 0, "total_parents": 3, "content": "one two three", "overlap_prefix_len": 0},
            {"doc_id": "d", "parent_index": 1, "total_parents": 3, "content": "three four five", "overlap_prefix_len": len("three")},
            {"doc_id": "d", "parent_index": 2, "total_parents": 3, "content": "five six seven", "overlap_prefix_len": len("five")},
        ]
        r = await notes_module_i.get_note(_FakeGN(chain), "d")
        check("overlap: 3-parent chain reassembles byte-perfectly",
              r.get("content") == "one two three four five six seven", f"got {r.get('content')!r}")

    asyncio.run(_run_getnote())

    # ---- #7: referenced_chunk_ids uses a paginated, fields-limited scan ----
    from vault.client import VaultClient

    class _FakeRef:
        def __init__(self, docs):
            self._docs = docs
            self.captured = None
        async def couch_find_all(self, db, selector, fields=None, page_size=2000, vault=False):
            self.captured = {"selector": selector, "fields": fields, "vault": vault}
            return list(self._docs)

    async def _run_ref():
        docs = [
            {"_id": "note-a", "children": ["h:1", "h:2"]},
            {"_id": "note-b", "children": ["h:2", "h:3"]},
            {"_id": "exclude-me", "children": ["h:9"]},
        ]
        fc = _FakeRef(docs)
        # call the REAL method with a fake self that supplies couch_find_all
        refs = await VaultClient.referenced_chunk_ids(fc, "llm-memory", "exclude-me")
        check("#7: union of children across notes, excluded note omitted",
              refs == {"h:1", "h:2", "h:3"}, f"got {refs}")
        check("#7: excluded note's chunk not referenced", "h:9" not in refs)
        check("#7: scan requests only _id+children (no full bodies)",
              fc.captured["fields"] == ["_id", "children"], f"got {fc.captured}")
        check("#7: scan uses vault headers", fc.captured["vault"] is True)

    asyncio.run(_run_ref())
else:
    check("Section I: vault/notes.py found", False, f"not found under {_mcp_src_dir_i}")

section_summary()

# ============================================================
# SECTION J: L5g — LiveSync lock gates WRITES (reads ungated)
# ============================================================
section("J: L5g — writes refuse while LiveSync is locked")

_mcp_src_dir_j = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcp-server", "src")
if os.path.isdir(os.path.join(_mcp_src_dir_j, "vault")):
    if _mcp_src_dir_j not in sys.path:
        sys.path.insert(0, _mcp_src_dir_j)
    from vault import conversations as _conv_j
    from vault import notes as _notes_j
    import asyncio

    class _FakeLockClient:
        def __init__(self, locked):
            self._locked = locked
            self.vault_llm = "llm-memory"
            self.puts = []
        async def is_locked(self, db):
            return self._locked
        async def couch_get(self, db, doc_id, vault=False):
            raise Exception("not found")     # no existing doc / chunk
        async def couch_put(self, db, doc_id, doc):
            self.puts.append(doc_id)
            return {"ok": True}
        async def referenced_chunk_ids(self, db, exclude_doc_id):
            return set()

    async def _run_lock():
        # locked -> both write tools refuse and write NOTHING
        lc = _FakeLockClient(locked=True)
        r = await _conv_j.save_chat_history(lc, "hello world content", "Test Convo")
        check("L5g: save_chat_history refuses while locked",
              r.get("locked") is True and "error" in r, f"r={r}")
        check("L5g: save_chat_history wrote nothing while locked", lc.puts == [], f"puts={lc.puts}")

        ln = _FakeLockClient(locked=True)
        r2 = await _notes_j.update_project_note(ln, "Briefs/x.md", "hello world content")
        check("L5g: update_project_note refuses while locked",
              r2.get("locked") is True and "error" in r2, f"r2={r2}")
        check("L5g: update_project_note wrote nothing while locked", ln.puts == [], f"puts={ln.puts}")

        # unlocked -> save_chat_history proceeds and writes (gate doesn't break the path)
        uc = _FakeLockClient(locked=False)
        r3 = await _conv_j.save_chat_history(uc, "hello world content", "Test Convo")
        check("L5g: save_chat_history proceeds when unlocked",
              str(r3.get("status", "")).startswith("saved") and len(uc.puts) >= 1, f"r3={r3}")

    asyncio.run(_run_lock())
else:
    check("Section J: vault/ found", False, f"not found under {_mcp_src_dir_j}")

section_summary()

# ============================================================
# SECTION K: derive_facets — root/category derivation (embed.py)
# ============================================================
section("K: derive_facets — root/category from doc_id path")

# root = segment 1; category = segment 2 ONLY when a further segment follows
# (i.e. segment 2 is a folder, not the filename). doc_id is already lowercased.
_facet_cases = [
    # doc_id, expected_root, expected_category
    ("projects/memory-vault.md",                 "projects",      None),          # note directly under root -> no category folder
    ("projects/synthetic data gen/notes.md",     "projects",      "synthetic data gen"),
    ("daily/2026/06/27/note.md",                 "daily",         "2026"),        # Daily category = year (harmless)
    ("archived/onenote/old/foo.md",              "archived",      "onenote"),
    ("tasks/general.md",                         "tasks",         None),
    ("tasks/work/sprint.md",                     "tasks",         "work"),
    ("conversations/2026/06/28/slug.md",         "conversations", "2026"),
    ("briefs/memory-vault.md",                   "briefs",        None),
    ("toplevel.md",                              "toplevel.md",   None),          # single-segment: root is the filename, no category
    ("",                                         "",              None),          # empty doc_id -> empty root
    ("a/b",                                      "a",             None),          # 2 segments: b is the leaf -> no category
    ("a/b/c",                                    "a",             "b"),           # 3 segments: b is a folder -> category
]
for _doc_id, _exp_root, _exp_cat in _facet_cases:
    _root, _cat = embed.derive_facets(_doc_id)
    check(f"derive_facets({_doc_id!r}) root == {_exp_root!r}",
          _root == _exp_root, f"got root={_root!r}")
    check(f"derive_facets({_doc_id!r}) category == {_exp_cat!r}",
          _cat == _exp_cat, f"got category={_cat!r}")

# Leading slashes / double slashes are tolerated (empty segments dropped)
_r, _c = embed.derive_facets("/projects//proj-x/note.md")
check("derive_facets tolerates leading/double slashes", _r == "projects" and _c == "proj-x",
      f"got root={_r!r} category={_c!r}")

# The reserved token constant is the 'd' spelling
check("embed.ARCHIVED_ROOT == 'archived'", embed.ARCHIVED_ROOT == "archived",
      f"got {embed.ARCHIVED_ROOT!r}")

section_summary()

# ============================================================
# SECTION L: build_search_filter — scoping/blocklist (client.py)
# ============================================================
section("L: build_search_filter — current/archived scoping + facets")

_bsf = client_module.build_search_filter

# Constant parity between embed.py and client.py — a mismatch would silently
# break the blocklist (embed writes one token, search hides another).
check("client.ARCHIVED_ROOT == embed.ARCHIVED_ROOT",
      client_module.ARCHIVED_ROOT == embed.ARCHIVED_ROOT,
      f"client={client_module.ARCHIVED_ROOT!r} embed={embed.ARCHIVED_ROOT!r}")

def _must(flt):      return (flt or {}).get("must", [])
def _mustnot(flt):   return (flt or {}).get("must_not", [])
def _has(conds, key, value):
    return any(c.get("key") == key and c.get("match", {}).get("value") == value for c in conds)

# 1. DEFAULT = current only -> must_not root==archived, no positive root
f_default = _bsf()
check("default: blocklist hides archived (must_not root==archived)",
      _has(_mustnot(f_default), "root", "archived"))
check("default: no positive root condition",
      not _has(_must(f_default), "root", "archived") and
      not any(c.get("key") == "root" for c in _must(f_default)))

# 2. include_archive=True -> NO root condition at all (current + archived)
f_incl = _bsf(include_archive=True)
check("include_archive: no must_not blocklist",
      not any(c.get("key") == "root" for c in _mustnot(f_incl)))
check("include_archive: no positive root condition",
      not any(c.get("key") == "root" for c in _must(f_incl)))

# 3. root='archived' -> archived ONLY (positive must, no blocklist)
f_arch = _bsf(root="archived")
check("root=archived: positive must root==archived",
      _has(_must(f_arch), "root", "archived"))
check("root=archived: no must_not blocklist (explicit root suppresses it)",
      not _mustnot(f_arch))

# 4. explicit current root (e.g. 'projects') -> positive root, no blocklist
f_proj = _bsf(root="projects")
check("root=projects: positive must root==projects", _has(_must(f_proj), "root", "projects"))
check("root=projects: no archived blocklist", not _mustnot(f_proj))

# 5. root is lowercased (case-insensitive facet)
f_caps = _bsf(root="Projects", category="Proj-X")
check("root is lowercased", _has(_must(f_caps), "root", "projects"))
check("category is lowercased", _has(_must(f_caps), "category", "proj-x"))

# 6. vault + category combine with AND alongside the default blocklist
f_combo = _bsf(vault="my-vault", category="proj-x")
check("combo: vault match present", _has(_must(f_combo), "vault", "my-vault"))
check("combo: category match present", _has(_must(f_combo), "category", "proj-x"))
check("combo: blocklist still applied (no explicit root)",
      _has(_mustnot(f_combo), "root", "archived"))

# 7. date ranges still land in must (regression: behavior preserved)
f_date = _bsf(ctime_from="2026-06-01T00:00:00Z", ctime_to="2026-06-30T00:00:00Z",
              mtime_from="2026-06-15T00:00:00Z")
_ctime = next((c for c in _must(f_date) if c.get("key") == "ctime"), None)
_mtime = next((c for c in _must(f_date) if c.get("key") == "mtime"), None)
check("ctime range gte/lte preserved",
      _ctime and _ctime["range"].get("gte") == "2026-06-01T00:00:00Z"
      and _ctime["range"].get("lte") == "2026-06-30T00:00:00Z", f"got {_ctime}")
check("mtime range gte-only preserved",
      _mtime and _mtime["range"].get("gte") == "2026-06-15T00:00:00Z"
      and "lte" not in _mtime["range"], f"got {_mtime}")
check("date-filtered default still carries the archived blocklist",
      _has(_mustnot(f_date), "root", "archived"))

# 8. root=archived wins over include_archive (explicit positive root)
f_both = _bsf(root="archived", include_archive=True)
check("root=archived + include_archive -> still archived-only positive match",
      _has(_must(f_both), "root", "archived") and not _mustnot(f_both))

section_summary()

# ============================================================
# FINAL RESULTS
# ============================================================
print()
print("=" * 65)
if failed == 0:
    print(f"  ✓ ALL {passed} TESTS PASSED")
else:
    print(f"  ✗ {failed} FAILURE(S) out of {passed + failed} tests — see above")
print("=" * 65)
print()
print("  Scope reminder:")
print("  This suite covers pure-logic functions only (date conversion,")
print("  validation, hashing, text formatting, chunk splitting, and the")
print("  limit<=0 early-return guard). It does NOT exercise real Qdrant")
print("  or CouchDB network calls — qdrant_search's HTTP request,")
print("  get_note/list_notes_by_metadata's actual database queries, and")
print("  the full embed_vault pipeline are NOT covered here.")
print()

sys.exit(0 if failed == 0 else 1)
