#!/usr/bin/env python3
"""
embed_test_suite.py
-------------------
Standalone test suite for embed.py logic.

Imports functions directly from embed.py — no copies to maintain.
Tests all pure-Python functions without requiring CouchDB, Ollama,
Qdrant, or any external services. Safe to run anytime.

Usage (from the repo root):
    python3 automated_tests/embed_test_suite.py
    # or in the tools container:
    docker exec memory-vault-tools python3 automated_tests/embed_test_suite.py

Sections:
    A  Child chunking — size guarantees
    B  enforce_minimum — all chunk positions and overlap stripping
    C  make_embedding_text — metadata header format
    D  make_point_id — stability, uniqueness, collision resistance
    E  format_duration — timing display
    F  Full pipeline simulation — real parent content end-to-end
"""

import sys
import os
import hashlib

# ---------------------------------------------------------------------------
# Import directly from embed.py
# .env is read at import time — harmless, no external calls made
# embed.py now lives in ../pipeline relative to this file (automated_tests/)
# ---------------------------------------------------------------------------
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pipeline"))

from embed import (
    split_into_children,
    make_embedding_text,
    make_point_id,
    format_duration,
    CHUNK_CHILD_SIZE,
    CHUNK_CHILD_OVERLAP,
    CHUNK_CHILD_MIN_SIZE,
)
import embed  # module handle for L5e writeback test (monkeypatch couch_request)
# The recursive splitter now lives in the shared text_split module (identical
# logic to sanitize.py's parent split — that's the point of this change).
from text_split import (
    split_raw,
    apply_overlap,
    enforce_minimum,
    split_text_with_overlap,
    SEPARATORS,
)

# nomic-embed-text: 8192 tokens ~= 32k chars
NOMIC_CHAR_LIMIT = 32000

# Worst-case child size after enforce_minimum merge
HARD_CEILING = CHUNK_CHILD_SIZE + CHUNK_CHILD_MIN_SIZE + 2

# ============================================================
# Test harness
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
    if section_failed == 0:
        print(f"  {'─' * 55}")
        print(f"  Section: {section_passed} passed, {section_failed} failed  ✓ all passed")
    else:
        print(f"  {'─' * 55}")
        print(f"  Section: {section_passed} passed, {section_failed} failed  ✗ failures above")

# ============================================================
# SECTION A: Child chunking — size guarantees
# ============================================================
section("A: Child chunking — size guarantees")

# A1: Edge cases
check("Empty string → 0 children",          len(split_into_children("")) == 0)
check("Whitespace only → 0 children",        len(split_into_children("   \n\n   ")) == 0)
check("Newlines only → 0 children",          len(split_into_children("\n\n\n\n")) == 0)
check("1 char → 1 child",                    len(split_into_children("x")) == 1)
check("100 chars → 1 child",                 len(split_into_children("A" * 100)) == 1)
check("400 chars → 1 child",                 len(split_into_children("A" * 400)) == 1)
check("800 chars exactly → 1 child",         len(split_into_children("A" * 800)) == 1)
check("800 char child ≤ CHUNK_CHILD_SIZE",   len(split_into_children("A" * 800)[0]) <= CHUNK_CHILD_SIZE)

# A2: soft size limit (functions like the parent). CHUNK_CHILD_SIZE is a SOFT
# target now — overlap is ALWAYS prepended even if it pushes a child past 800, so
# children may exceed it by up to the overlap. The invariants that DO hold for
# every child: within the embedding hard limit, and (when >1 child) never under
# min_size.
for parent_size in [400, 800, 1000, 1500, 2000, 3000, 3800, 4000]:
    parent = ("Content sentence about meetings and infrastructure. " * 100)[:parent_size]
    children = split_into_children(parent)
    check(f"Parent {parent_size} chars — all children within nomic limit",
          all(len(c) <= NOMIC_CHAR_LIMIT for c in children))
    check(f"Parent {parent_size} chars — no child under min (unless lone)",
          len(children) <= 1 or all(len(c) >= CHUNK_CHILD_MIN_SIZE for c in children),
          f"sizes: {[len(c) for c in children]}")

# A3: Worst-case merged parent
worst = ("W " * 3001)[:HARD_CEILING]
children = split_into_children(worst)
check("Worst-case merged parent → children produced", len(children) > 0)
check("Worst-case merged parent — all within nomic limit",
      all(len(c) <= NOMIC_CHAR_LIMIT for c in children))
info(f"{len(children)} children from {len(worst)}-char parent, max: {max(len(c) for c in children)} chars")

# A4: overlap is ALWAYS present now (the child-splitter fix). The old child code
# dropped the overlap whenever prefix+chunk would exceed 800 (a HARD limit); the
# shared splitter treats 800 as SOFT and always prepends, so EVERY internal
# boundary carries overlap — the context that was being lost at dense boundaries.
full_parent = ("Meeting content paragraph. " * 200)[:4000]
children = split_into_children(full_parent)
check("4000-char parent → multiple children", len(children) > 1)
def _child_overlap(a, b, cap):
    k = min(len(a), len(b), cap); best = 0
    for n in range(1, k + 1):
        if a[-n:] == b[:n]:
            best = n
    return best
_ovs = [_child_overlap(children[i - 1], children[i], CHUNK_CHILD_OVERLAP)
        for i in range(1, len(children))]
check("4000-char parent — EVERY internal boundary has overlap (>0), none dropped",
      len(_ovs) > 0 and all(o > 0 for o in _ovs), f"boundary overlaps: {_ovs}")
check("4000-char parent — all children within nomic limit",
      all(len(c) <= NOMIC_CHAR_LIMIT for c in children))
info(f"Child sizes: {[len(c) for c in children]}, overlaps: {_ovs}")

# A5: No child under min_size (enforce_minimum guarantee)
for parent_size in [500, 1000, 2000, 3000, 4000]:
    parent = ("Meeting transcript content. " * 200)[:parent_size]
    children = split_into_children(parent)
    violations = [c for c in children if len(c) < CHUNK_CHILD_MIN_SIZE]
    check(f"Parent {parent_size} chars — no child under min_size ({CHUNK_CHILD_MIN_SIZE})",
          len(violations) == 0,
          f"undersized children: {[len(c) for c in violations]}")

# A6: Dialogue transcript — realistic meeting note content
transcript = "\n\n".join([
    f"Unknown: This is dialogue line {i} discussing the alert system and monitoring." * 2
    for i in range(60)
])
children = split_into_children(transcript[:4000])
check("Dialogue transcript — children produced",  len(children) > 0)
check("Dialogue transcript — no child under min", all(len(c) >= CHUNK_CHILD_MIN_SIZE for c in children))
check("Dialogue transcript — all within nomic",   all(len(c) <= NOMIC_CHAR_LIMIT for c in children))
info(f"Dialogue: {len(children)} children, sizes: {[len(c) for c in children]}")

# A7: child-chunking property fuzz — the invariants that make children "function
# like the parent" hold across many random parent contents: within the embedding
# limit, no child under min (unless lone), and overlap present at EVERY internal
# boundary (the fix — old code dropped it at dense boundaries).
import random as _rnd
_rnd.seed(4242)
_p_ok = _ov_ok = _min_ok = True
for _ in range(3000):
    toks = ["word", "a", "meeting", " ", "\n", "\n\n", ". ", "", "Z" * _rnd.randint(1, 40)]
    parent = "".join(_rnd.choice(toks) for _ in range(_rnd.randint(0, 120)))
    kids = split_into_children(parent)
    if any(len(c) > NOMIC_CHAR_LIMIT for c in kids):
        _p_ok = False
    if len(kids) > 1 and any(len(c) < CHUNK_CHILD_MIN_SIZE for c in kids):
        _min_ok = False
    for i in range(1, len(kids)):
        if _child_overlap(kids[i - 1], kids[i], CHUNK_CHILD_OVERLAP) == 0:
            _ov_ok = False
check("A7 fuzz: no child ever exceeds embedding limit", _p_ok)
check("A7 fuzz: no child under min_size (unless lone)", _min_ok)
check("A7 fuzz: overlap present at EVERY internal child boundary (never dropped)", _ov_ok)

section_summary()

# ============================================================
# SECTION B: enforce_minimum — all positions and overlap
# ============================================================
section("B: enforce_minimum — all chunk positions and overlap stripping")

# enforce_minimum now operates on (content, overlap_prefix_len) pairs (the shared
# text_split logic): merges by content size, INHERITS the left-most overlap
# length, strips the right piece's OWN tracked overlap, and injects NO separator.
def _c(pieces):  return [p[0] for p in pieces]

# B1: last-chunk behavior
r = enforce_minimum([("A" * 700, 0), ("B" * 300, 0)], CHUNK_CHILD_MIN_SIZE)
check("Last chunk (300) under min → merges",            len(r) == 1)
check("Merged may exceed CHUNK_CHILD_SIZE (BY DESIGN)", len(r[0][0]) > CHUNK_CHILD_SIZE)
check("Merged = left + right, no injected separator",   r[0][0] == "A" * 700 + "B" * 300)
info(f"merged: {len(r[0][0])} chars")

r = enforce_minimum([("A" * 700, 0), ("B" * 400, 0)], CHUNK_CHILD_MIN_SIZE)
check("Last chunk at min_size stays separate",          len(r) == 2)

r = enforce_minimum([("A" * 700, 0), ("B" * 399, 0)], CHUNK_CHILD_MIN_SIZE)
check("Last chunk just under min merges",               len(r) == 1)

r = enforce_minimum([("A" * 300, 0)], CHUNK_CHILD_MIN_SIZE)
check("Single chunk under min — no partner, stays",     len(r) == 1)

r = enforce_minimum([("A" * 700, 0), ("B" * 700, 0), ("C" * 50, 0)], CHUNK_CHILD_MIN_SIZE)
check("3 chunks, tiny last → last two merge",           len(r) == 2)
check("First chunk unchanged",                          r[0][0] == "A" * 700)

# B2: middle / first-chunk positions
r = enforce_minimum([("A" * 780, 0), ("B" * 178, 0), ("C" * 799, 0), ("D" * 799, 0)], CHUNK_CHILD_MIN_SIZE)
check("Middle chunk (178) under min → merged",          len(r) == 3,
      f"got {len(r)} chunks: {[len(c) for c in _c(r)]}")
check("No chunk under min after middle merge",
      all(len(c) >= CHUNK_CHILD_MIN_SIZE for c in _c(r)), f"sizes: {[len(c) for c in _c(r)]}")

r = enforce_minimum([("A" * 50, 0), ("B" * 700, 0), ("C" * 700, 0)], CHUNK_CHILD_MIN_SIZE)
check("First chunk (50) under min → merges into right", len(r) == 2)
check("No chunk under min after first merge",
      all(len(c) >= CHUNK_CHILD_MIN_SIZE for c in _c(r)))

r = enforce_minimum([("A" * 700, 0), ("B" * 50, 0), ("C" * 700, 0)], CHUNK_CHILD_MIN_SIZE)
check("Middle chunk (50) under min → merges into smaller neighbor", len(r) == 2)
check("No chunk under min after middle merge",
      all(len(c) >= CHUNK_CHILD_MIN_SIZE for c in _c(r)))

r = enforce_minimum(
    [("A" * 700, 0), ("B" * 50, 0), ("C" * 700, 0), ("D" * 50, 0), ("E" * 700, 0)],
    CHUNK_CHILD_MIN_SIZE)
check("Multiple small chunks — all resolved",
      all(len(c) >= CHUNK_CHILD_MIN_SIZE for c in _c(r)), f"sizes: {[len(c) for c in _c(r)]}")

# B3: overlap stripping on merge — right's tracked overlap removed, no sep injected
prefix = "OVERLAP_PREFIX_HERE_XYZ"
left   = ("X" * 680 + prefix, 0)
right  = (prefix + "Y" * 50, len(prefix))       # right's leading prefix is its overlap
result = enforce_minimum([left, right], CHUNK_CHILD_MIN_SIZE)
check("Overlap strip — one chunk after merge",          len(result) == 1)
merged = result[0][0]
check("Overlap prefix appears exactly once",            merged.count(prefix) == 1,
      f"appeared {merged.count(prefix)} times")
check("Right content preserved after strip",            "Y" * 50 in merged)
check("Merged = left + right-minus-overlap, no injected sep",
      merged == "X" * 680 + prefix + "Y" * 50)
check("Merged inherits left overlap length",            result[0][1] == 0)

section_summary()

# ============================================================
# SECTION C: make_embedding_text — metadata header format
# ============================================================
section("C: make_embedding_text — metadata header format")

# C1: Basic structure
result = make_embedding_text("child content here", "2026-06-09", "2026-06-15", "My Note", "personal/daily/note.md")
check("Header and content separated by \\n\\n",   "\n\n" in result)
parts = result.split("\n\n", 1)
check("Exactly two parts (header + content)",      len(parts) == 2)
header, content = parts
check("Content preserved exactly",                 content == "child content here")

# C2: Header fields
check("ctime in header",                           "2026-06-09 (created)" in header)
check("mtime in header",                           "2026-06-15 (modified)" in header)
check("title in header",                           "My Note" in header)
check("doc_id in header",                          "personal/daily/note.md" in header)
check("Pipe separators in header",                 header.count("|") == 3)
check("Header format exact",
      header == "2026-06-09 (created) | 2026-06-15 (modified) | My Note | personal/daily/note.md")

# C3: Edge cases
r = make_embedding_text("content", "unknown", "unknown", "01", "personal/daily/2026/06/01.md")
check("unknown dates handled",                     "unknown (created)" in r)
check("Short title handled",                       "01" in r)

# L5e: a FULL RFC3339 datetime input must be trimmed to DATE ONLY in the header
# (the header is natural-language context; time-of-day is semantic noise there).
r_dt = make_embedding_text("content", "2026-06-12T12:44:38Z", "2026-06-20T09:00:00Z", "T", "d.md")
check("L5e: full datetime ctime -> date-only in header",
      "2026-06-12 (created)" in r_dt and "T12:44:38Z" not in r_dt, r_dt)
check("L5e: full datetime mtime -> date-only in header",
      "2026-06-20 (modified)" in r_dt and "T09:00:00Z" not in r_dt, r_dt)

r = make_embedding_text("content", "2026-06-16", "2026-06-16", "2026-06-16", "personal/daily/2026/06/2026-06-16.md")
check("Date-as-title handled",                     "2026-06-16" in r)

r = make_embedding_text("multi\n\nline\n\ncontent", "2026-06-09", "2026-06-09", "Title", "doc.md")
check("Multi-paragraph content preserved",         "multi\n\nline\n\ncontent" in r)

r = make_embedding_text("", "2026-06-09", "2026-06-09", "Title", "doc.md")
check("Empty content → header only (no crash)",    len(r) > 0)

# C4: optional attendees/topics — appended to the header ONLY when present, so a
# note is findable by attendee/topic; absent → header byte-identical to before.
r = make_embedding_text("body", "2026-06-22", "2026-06-22", "Meeting", "d.md")
check("C4: no attendees/topics → header unchanged (3 pipes)",
      r.split("\n\n", 1)[0].count("|") == 3)
check("C4: absent → no Attendees/Topics labels",
      "Attendees:" not in r and "Topics:" not in r)

r = make_embedding_text("body", "2026-06-22", "2026-06-22", "Meeting", "d.md",
                        attendees=["Luc", "QA Team"], topics=["parallel pipeline", "CI/CD"])
h, body = r.split("\n\n", 1)
check("C4: attendees appended as natural language", "| Attendees: Luc, QA Team" in h, h)
check("C4: topics appended as natural language",    "| Topics: parallel pipeline, CI/CD" in h, h)
check("C4: content still separated and preserved",  body == "body")

r = make_embedding_text("body", "2026-06-22", "2026-06-22", "Meeting", "d.md", attendees=["QA Team"])
h = r.split("\n\n", 1)[0]
check("C4: attendees only → Attendees added, no Topics",
      "| Attendees: QA Team" in h and "Topics:" not in h, h)

r = make_embedding_text("body", "2026-06-22", "2026-06-22", "Meeting", "d.md", topics=["ci"])
h = r.split("\n\n", 1)[0]
check("C4: topics only → Topics added, no Attendees",
      "| Topics: ci" in h and "Attendees:" not in h, h)

r = make_embedding_text("body", "2026-06-22", "2026-06-22", "Meeting", "d.md", attendees=[], topics=[])
check("C4: empty lists behave like absent (no labels)",
      "Attendees:" not in r and "Topics:" not in r)

# L5e part 2: mark_parent_embedded persists the resolved RFC3339 ctime/mtime back
# onto the parent doc so get_note (reads the doc) == search (reads the payload).
import datetime as _dt_l5e
_orig_cr = embed.couch_request
try:
    embed.couch_request = lambda *a, **k: {"ok": True}   # no real CouchDB write
    _pdoc = {"_id": "p:x:parent:0", "doc_id": "x", "ctime": "unknown", "mtime": "unknown"}
    embed.mark_parent_embedded(
        _pdoc, 2, ["pt1", "pt2"],
        _dt_l5e.datetime(2026, 6, 25, tzinfo=_dt_l5e.timezone.utc),
        "2026-06-12T12:44:38Z", "2026-06-20T09:00:00Z")
    check("L5e: writeback sets resolved ctime on parent doc",
          _pdoc["ctime"] == "2026-06-12T12:44:38Z", _pdoc.get("ctime"))
    check("L5e: writeback sets resolved mtime on parent doc",
          _pdoc["mtime"] == "2026-06-20T09:00:00Z", _pdoc.get("mtime"))
    check("L5e: writeback still marks embedded=True", _pdoc.get("embedded") is True)
finally:
    embed.couch_request = _orig_cr

# C4: Embedding text is always larger than child content
for size in [100, 400, 800]:
    child = "A " * (size // 2)
    embedding_text = make_embedding_text(child, "2026-06-09", "2026-06-15", "Test", "test.md")
    check(f"Embedding text ({size}-char child) larger than child alone",
          len(embedding_text) > len(child))

section_summary()

# ============================================================
# SECTION D: make_point_id — stability, uniqueness, range
# ============================================================
section("D: make_point_id — stability, uniqueness, collision resistance")

# D1: Stability — same inputs always produce same ID
id1 = make_point_id("my-vault", "personal/daily/note.md", 0, 0)
id2 = make_point_id("my-vault", "personal/daily/note.md", 0, 0)
check("Same inputs → same point_id (stable)",      id1 == id2)

# D2: Different inputs → different IDs
id_a = make_point_id("my-vault", "note.md", 0, 0)
id_b = make_point_id("my-vault", "note.md", 0, 1)   # different child
id_c = make_point_id("my-vault", "note.md", 1, 0)   # different parent
id_d = make_point_id("my-vault", "other.md", 0, 0)  # different doc_id
id_e = make_point_id("llm-memory", "note.md", 0, 0) # different vault

check("Different child_index → different ID",      id_a != id_b)
check("Different parent_index → different ID",     id_a != id_c)
check("Different doc_id → different ID",           id_a != id_d)
check("Different vault → different ID",            id_a != id_e)
check("All five IDs unique",                       len({id_a, id_b, id_c, id_d, id_e}) == 5)

# D3: Range — within JavaScript safe integer limit (2^53)
JS_SAFE_MAX = 2**53
check("Point ID > 0",                              id_a > 0)
check("Point ID < 2^53 (JS safe integer limit)",   id_a < JS_SAFE_MAX)
check("Point ID is int",                           isinstance(id_a, int))

# D4: Range check across real-world IDs from production logs
production_ids = [
    make_point_id("my-vault", "personal/daily/2026/06/2026-06-09.md", p, c)
    for p in range(12) for c in range(8)
]
check("All production-pattern IDs within JS safe range",
      all(0 < pid < JS_SAFE_MAX for pid in production_ids))
check("All production-pattern IDs unique (no collisions)",
      len(set(production_ids)) == len(production_ids))
info(f"Checked {len(production_ids)} IDs — all unique, all within range")

# D5: Known values from production run — regression test
# These IDs appeared in actual embed.py logs for 2026-06-09.md
known = make_point_id("my-vault", "personal/daily/2026/06/2026-06-09.md", 0, 0)
check("Known production ID stable across runs",    known == 46730168844202)

known2 = make_point_id("my-vault", "personal/daily/2026/06/01.md", 0, 0)
check("Known production ID for 01.md stable",      known2 == 10948376198954)

# D6: SHA256 independence from Python hash()
# Python's hash() is randomized — SHA256 must be used instead
import hashlib
key    = "my-vault:personal/daily/note.md:parent:0:child:0"
digest = hashlib.sha256(key.encode()).digest()
expected = int.from_bytes(digest[:6], "big")
check("make_point_id uses SHA256 not hash()",      make_point_id("my-vault", "personal/daily/note.md", 0, 0) == expected)

section_summary()

# ============================================================
# SECTION E: format_duration — timing display
# ============================================================
section("E: format_duration — timing display")

check("0.0s",                    format_duration(0.0) == "0.0s")
check("0.3s",                    format_duration(0.3) == "0.3s")
check("1.0s",                    format_duration(1.0) == "1.0s")
check("59.9s",                   format_duration(59.9) == "59.9s")
check("60s → 1m 0.0s",          format_duration(60.0) == "1m 0.0s")
check("61s → 1m 1.0s",          format_duration(61.0) == "1m 1.0s")
check("90s → 1m 30.0s",         format_duration(90.0) == "1m 30.0s")
check("120s → 2m 0.0s",         format_duration(120.0) == "2m 0.0s")
check("178s → 2m 58.0s",        format_duration(178.0) == "2m 58.0s")
check("3600s → 60m 0.0s",       format_duration(3600.0) == "60m 0.0s")
check("Returns string",          isinstance(format_duration(1.5), str))

section_summary()

# ============================================================
# SECTION F: Full pipeline simulation — real parent content
# ============================================================
section("F: Full pipeline simulation — real parent content end-to-end")

# Simulate what embed.py does to each parent:
#   1. split_into_children
#   2. make_embedding_text for each child
#   3. make_point_id for each child
# No embedding calls — just the pure logic chain

def simulate_parent(vault, doc_id, parent_index, content, ctime, mtime, title):
    children = split_into_children(content)
    results  = []
    for c_idx, child in enumerate(children):
        embedding_text = make_embedding_text(child, ctime, mtime, title, doc_id)
        point_id       = make_point_id(vault, doc_id, parent_index, c_idx)
        results.append({
            "child_index":    c_idx,
            "child_size":     len(child),
            "embedding_size": len(embedding_text),
            "point_id":       point_id,
        })
    return results

# F1: Small note (single parent, few children)
small = ("Had my annual checkup with Dr. Patricia Mills. "
         "She reviewed my recent bloodwork and said my cholesterol is slightly elevated. "
         "Recommended cutting back on red meat and increasing cardio. "
         "Blood pressure is good. Next appointment in 6 months. ") * 5
results = simulate_parent("my-vault", "personal/daily/doctor visit.md", 0,
                           small[:991], "2026-06-13", "2026-06-13", "Doctor Visit")
check("Doctor Visit: children produced",                  len(results) > 0)
check("Doctor Visit: all children above min",
      all(r["child_size"] >= CHUNK_CHILD_MIN_SIZE for r in results))
check("Doctor Visit: embedding text larger than child",
      all(r["embedding_size"] > r["child_size"] for r in results))
check("Doctor Visit: all point_ids unique",
      len(set(r["point_id"] for r in results)) == len(results))
info(f"Doctor Visit: {len(results)} children, sizes: {[r['child_size'] for r in results]}")

# F2: Large meeting transcript (multiple parents)
dialogue = "\n\n".join([
    f"Unknown: So when you look at the alert system we need to consider the following points about monitoring."
    f" The infrastructure team has been working on this for several weeks now."
    f" I think we should schedule a follow-up meeting to discuss the details."
] * 5)

for parent_idx in range(3):
    content = dialogue[parent_idx*3800:(parent_idx+1)*3800]
    if not content.strip():
        continue
    results = simulate_parent("my-vault", "personal/daily/2026/06/2026-06-09.md",
                               parent_idx, content, "2026-06-09", "2026-06-15", "2026-06-09")
    check(f"Meeting transcript parent {parent_idx}: children produced",
          len(results) > 0)
    check(f"Meeting transcript parent {parent_idx}: no child under min",
          all(r["child_size"] >= CHUNK_CHILD_MIN_SIZE for r in results),
          f"sizes: {[r['child_size'] for r in results]}")
    check(f"Meeting transcript parent {parent_idx}: point_ids unique",
          len(set(r["point_id"] for r in results)) == len(results))

# F3: Cross-parent point_id uniqueness — same doc, different parents
all_ids = []
for parent_idx in range(12):
    content = dialogue[:(3800 if parent_idx < 11 else 4066)]
    results = simulate_parent("my-vault", "personal/daily/2026/06/2026-06-09.md",
                               parent_idx, content, "2026-06-09", "2026-06-15", "2026-06-09")
    all_ids.extend(r["point_id"] for r in results)

check("Cross-parent: all point_ids unique across 12 parents",
      len(set(all_ids)) == len(all_ids),
      f"{len(all_ids)} IDs, {len(set(all_ids))} unique")
info(f"Cross-parent check: {len(all_ids)} total point_ids, all unique")

# F4: Cross-vault point_id uniqueness — same doc_id different vaults
id_my    = make_point_id("my-vault",   "personal/daily/note.md", 0, 0)
id_llm   = make_point_id("llm-memory", "personal/daily/note.md", 0, 0)
check("Same doc_id in different vaults → different IDs", id_my != id_llm)

# F5: skip_pii frontmatter doesn't affect child splitting
skip_pii_content = "---\nskip_pii: true\n---\n\n" + ("Terminal output content. " * 100)[:3900]
results = simulate_parent("my-vault", "personal/daily/2026/06/13a.md", 0,
                           skip_pii_content, "2026-06-14", "2026-06-17", "13A")
check("skip_pii note: children produced",             len(results) > 0)
check("skip_pii note: frontmatter in first child",
      "skip_pii" in split_into_children(skip_pii_content)[0])
check("skip_pii note: all children above min",
      all(r["child_size"] >= CHUNK_CHILD_MIN_SIZE for r in results))
info(f"skip_pii note: {len(results)} children, sizes: {[r['child_size'] for r in results]}")

# F6: Re-embed idempotency — same parent produces same point_ids
content = ("Alert monitoring discussion content. " * 100)[:3968]
results1 = simulate_parent("my-vault", "personal/daily/2026/06/2026-06-09.md",
                             0, content, "2026-06-09", "2026-06-15", "2026-06-09")
results2 = simulate_parent("my-vault", "personal/daily/2026/06/2026-06-09.md",
                             0, content, "2026-06-09", "2026-06-15", "2026-06-09")
check("Re-embed produces identical point_ids (idempotent)",
      [r["point_id"] for r in results1] == [r["point_id"] for r in results2])
check("Re-embed produces identical child sizes",
      [r["child_size"] for r in results1] == [r["child_size"] for r in results2])

section_summary()

# ============================================================
# SECTION: couch_find_all — Mango bookmark pagination (#5)
# ============================================================
# Proves the bookmark-paging algorithm shared by embed.py, cleanup.py, and
# client.py's couch_find_all: accumulate pages until a short/empty one, re-send
# each page's bookmark, forward `fields`, and never loop forever. This replaces
# the old flat limit:10000 that silently dropped docs past 10k.
section("couch_find_all — bookmark pagination (#5)")

import embed as _embed_mod

def _paged_couch(pages):
    state = {"i": 0, "bookmarks": [], "fields": []}
    def _req(method, url, data=None):
        d = data or {}
        state["bookmarks"].append(d.get("bookmark"))
        state["fields"].append(d.get("fields"))
        docs, bm = pages[state["i"]]
        state["i"] += 1
        return {"docs": docs, "bookmark": bm}
    return _req, state

def _run_cfa(module, pages, **kw):
    fake, state = _paged_couch(pages)
    orig = module.couch_request
    try:
        module.couch_request = fake
        out = module.couch_find_all("pipeline-state", {"type": "parent_chunk"}, **kw)
    finally:
        module.couch_request = orig
    return out, state

# 1) single short page → one request, those docs, no bookmark on first call
out, st = _run_cfa(_embed_mod, [([{"_id": "a"}, {"_id": "b"}], "bm1")], page_size=10)
check("single short page → all docs", [d["_id"] for d in out] == ["a", "b"])
check("single short page → exactly one request", st["i"] == 1)
check("first request sends no bookmark", st["bookmarks"][0] is None)

# 2) exact-multiple boundary → terminating empty fetch, bookmarks chained
pages = [([{"_id": "1"}, {"_id": "2"}], "bm1"),
         ([{"_id": "3"}, {"_id": "4"}], "bm2"),
         ([], "bm3")]
out, st = _run_cfa(_embed_mod, pages, page_size=2)
check("exact-multiple → all 4 docs", [d["_id"] for d in out] == ["1", "2", "3", "4"])
check("exact-multiple → 3 requests (last empty)", st["i"] == 3)
check("page 2 re-sends page 1's bookmark", st["bookmarks"][1] == "bm1")
check("page 3 re-sends page 2's bookmark", st["bookmarks"][2] == "bm2")

# 3) non-multiple multi-page → stops on the short page, no extra fetch
pages = [([{"_id": "x"}, {"_id": "y"}, {"_id": "z"}], "bm1"),
         ([{"_id": "w"}], "bm2")]
out, st = _run_cfa(_embed_mod, pages, page_size=3)
check("non-multiple → all 4 docs", [d["_id"] for d in out] == ["x", "y", "z", "w"])
check("non-multiple → 2 requests (short page ends it)", st["i"] == 2)

# 4) fields forwarded on the request
out, st = _run_cfa(_embed_mod, [([{"doc_id": "d"}], None)], fields=["doc_id"], page_size=5)
check("fields forwarded to _find", st["fields"][0] == ["doc_id"])

# 5) defensive: full page but no bookmark → stop (never loop forever)
out, st = _run_cfa(_embed_mod, [([{"_id": "p"}, {"_id": "q"}], None)], page_size=2)
check("full page w/ no bookmark → stops", [d["_id"] for d in out] == ["p", "q"] and st["i"] == 1)

# 6) empty result set
out, st = _run_cfa(_embed_mod, [([], None)], page_size=2)
check("empty result → [] in one call", out == [] and st["i"] == 1)

# 7) cleanup.py carries the identical helper — verify it pages too
try:
    import cleanup as _cleanup_mod
    out2, st2 = _run_cfa(
        _cleanup_mod,
        [([{"_id": "1"}], "b1"), ([{"_id": "2"}], "b2"), ([], "b3")],
        page_size=1,
    )
    check("cleanup.couch_find_all pages identically",
          [d["_id"] for d in out2] == ["1", "2"] and st2["i"] == 3)
except Exception as _e:
    check("cleanup.couch_find_all importable & pages", False, f"err: {_e}")

section_summary()

# ============================================================
# SECTION G: retry wiring — embed_text call is wrapped with retry
# ============================================================
# The actual retry lives inline in embed_vault (which needs CouchDB/Qdrant to
# run), so here we assert the two things a regression could break: the schedule
# constant, and that embed's imported call_with_retry actually retries a
# transient failure through the real embed_text seam using embed's own callback.
# The retry MECHANISM itself is covered exhaustively by retry_util_test_suite.py.
import email.message as _emsg
import urllib.error as _uerr
import retry_util as _ru

def _http_error(code):
    return _uerr.HTTPError("http://api", code, "err", _emsg.Message(), None)

section("G: retry wiring (embed_text)")

check("EMBED_RETRY_DELAYS is 15/30/60/120",
      embed.EMBED_RETRY_DELAYS == [15.0, 30.0, 60.0, 120.0],
      detail=str(embed.EMBED_RETRY_DELAYS))
check("embed uses the shared retry helper",
      embed.call_with_retry is _ru.call_with_retry)

# Simulate the call site: embed_text fails twice with a transient 503 then
# succeeds. Drive it through embed's imported helper + callback with a 0-delay
# schedule (real sleep(0), no waiting).
_orig_embed_text = embed.embed_text
_n = {"c": 0}

def _fake_503_then_ok(_text):
    _n["c"] += 1
    if _n["c"] <= 2:
        raise _http_error(503)
    return [0.1] * embed.EMBEDDING_DIMENSIONS

embed.embed_text = _fake_503_then_ok
try:
    vec = embed.call_with_retry(lambda: embed.embed_text("hello"),
                                [0, 0, 0], on_retry=embed._log_embed_retry)
    check("embed_text retried 503 twice then succeeded", _n["c"] == 3)
    check("retry returned the eventual vector", len(vec) == embed.EMBEDDING_DIMENSIONS)
finally:
    embed.embed_text = _orig_embed_text

# A permanent 401 must NOT be retried — fails fast on the first call.
_n["c"] = 0

def _fake_401(_text):
    _n["c"] += 1
    raise _http_error(401)

embed.embed_text = _fake_401
try:
    raised = None
    try:
        embed.call_with_retry(lambda: embed.embed_text("hi"), [0, 0, 0],
                              on_retry=embed._log_embed_retry)
    except _uerr.HTTPError as e:
        raised = e
    check("permanent 401 fails fast (1 call)", _n["c"] == 1)
    check("permanent 401 propagates", getattr(raised, "code", None) == 401)
finally:
    embed.embed_text = _orig_embed_text

section_summary()

# ============================================================
# FINAL RESULTS
# ============================================================
print()
print("=" * 65)
if failed == 0:
    print(f"  ✓ ALL {passed} TESTS PASSED — embed.py is production ready")
else:
    print(f"  ✗ {failed} FAILURE(S) out of {passed + failed} tests — see above")
print("=" * 65)
print()
print("  Known acceptable behaviors (not failures):")
print(f"  • Last child may exceed CHUNK_CHILD_SIZE ({CHUNK_CHILD_SIZE})")
print(f"    enforce_minimum by design — avoids tiny orphan chunks")
print(f"  • Hard ceiling after merge ~{HARD_CEILING} chars — always within nomic limit")
print(f"  • nomic-embed-text limit ~{NOMIC_CHAR_LIMIT} chars — all chunks safe")
print(f"  • skip_pii frontmatter appears in first child (BY DESIGN)")
print(f"    Semantic search for skip_pii notes is a feature, not a bug")
print()

sys.exit(0 if failed == 0 else 1)
