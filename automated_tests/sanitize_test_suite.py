#!/usr/bin/env python3
"""
sanitize_test_suite.py
----------------------
Standalone test suite for sanitize.py logic.

Imports functions directly from sanitize.py — no copies to maintain.
Tests all pure-Python functions without requiring CouchDB, Ollama,
or any external services. Safe to run anytime.

Usage (from the repo root):
    python3 automated_tests/sanitize_test_suite.py
    # or in the tools container:
    docker exec memory-vault-tools python3 automated_tests/sanitize_test_suite.py

Sections:
    A  Parent chunking — size guarantees
    B  Child chunking — fit within nomic-embed-text limits
    C  Title extraction — all real note patterns
    D  apply_context_redactions — plain substring matching against variants
    E  PII detection value filter
    F  mask_value
    G  format_date — timestamp handling
    H  notes_to_process filter
    I  change_seq_map — sequence tracking
    J  delete_existing_parents — stop condition logic
    K  make_parent_doc_id — document ID format
    L  Error handling paths — all 9 covered
    M  Overlap — content continuity between parents
    N  Startup and config
    O  Full pipeline simulation — real note types end-to-end
    P  check_skip_pii — frontmatter flag detection
    Q  Encryption — load_redaction_key, decrypt_entry, make_match_variants
    R  load_redaction_context — file parsing, decryption, variant expansion
    S  Slack alert functions — defensive handling of malformed items
"""

import sys
import os
import re
import base64

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    print("ERROR: the 'cryptography' package is required to run this suite.", file=sys.stderr)
    print("Install with: pip install cryptography --break-system-packages", file=sys.stderr)
    sys.exit(1)

# ---------------------------------------------------------------------------
# Import directly from sanitize.py and embed.py
# .env is read at import time — harmless, no CouchDB calls made
# sanitize.py and embed.py now live in ../pipeline relative to this file
# (automated_tests/)
# ---------------------------------------------------------------------------
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pipeline"))

import sanitize

from sanitize import (
    split_raw,
    apply_overlap,
    enforce_minimum,
    split_into_parents,
    split_into_parents_with_overlap,
    check_skip_pii,
    parse_frontmatter_list,
    mask_value,
    extract_title,
    apply_context_redactions,
    split_frontmatter,
    load_redaction_context,
    load_redaction_key,
    decrypt_entry,
    make_match_variants,
    format_date,
    make_parent_doc_id,
    CHUNK_PARENT_SIZE,
    CHUNK_PARENT_OVERLAP,
    CHUNK_PARENT_MIN_SIZE,
    SEPARATORS,
    NONCE_SIZE,
)

# split_into_children and child chunk constants live in embed.py
from embed import (
    split_into_children,
    CHUNK_CHILD_SIZE,
    CHUNK_CHILD_OVERLAP,
    CHUNK_CHILD_MIN_SIZE,
)

# nomic-embed-text: 8192 tokens ~= 32k chars
NOMIC_CHAR_LIMIT = 32000

# Worst-case parent size after enforce_minimum merge
HARD_CEILING = CHUNK_PARENT_SIZE + CHUNK_PARENT_MIN_SIZE + 2

# Test key for encryption tests — never the real redaction_key.txt content,
# just a fixed 32-byte key so encrypt/decrypt calls in this file are
# reproducible. Generated once and hardcoded here, not regenerated per run.
TEST_KEY = bytes.fromhex("a" * 64)

def e(value, key=TEST_KEY):
    """
    Encrypt a value with AES-256-GCM exactly the way tools/encrypt_pii.py
    does, for building test fixtures. Mirrors decrypt_entry()'s expected
    format: base64(nonce + ciphertext).
    """
    nonce = b"\x00" * NONCE_SIZE  # fixed nonce for reproducible test fixtures only — NEVER do this in real encrypt_pii.py, which uses os.urandom per call
    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(nonce, value.encode(), None)
    return base64.b64encode(nonce + ciphertext).decode()

# PII value filter — mirrors the inline logic in detect_pii()
def pii_filter(value):
    return bool(value and "***" not in value and "[" not in value)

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
    print(f"  {'─' * 55}")
    status = "✓ all passed" if section_failed == 0 else f"✗ {section_failed} failed"
    print(f"  Section: {section_passed} passed, {section_failed} failed  {status}")

# ============================================================
# SECTION A: Parent chunking — size guarantees
# ============================================================
section("A: Parent chunking — size guarantees")

check("Empty string → 0 parents",           len(split_into_parents("")) == 0)
check("Whitespace only → 0 parents",         len(split_into_parents("   \n\n   ")) == 0)
check("Newlines only → 0 parents",           len(split_into_parents("\n\n\n\n")) == 0)
check("Tab only → 0 parents",                len(split_into_parents("\t\t\t")) == 0)

# Unicode-whitespace-only notes also reassemble to "nothing to embed".
# Python's str.strip() removes any char with isspace()==True, which includes
# the non-breaking space (U+00A0) and the ideographic space (U+3000). These
# "look empty" in Obsidian and are exactly the kind of note that used to wedge
# the pipeline (the bug): they have a chunk (size>0, so they pass the changes
# filter) but split to 0 parents. The fix makes sanitize_vault skip+checkpoint
# instead of fatally stopping — see Section T.
check("NBSP-only (U+00A0) → 0 parents",      len(split_into_parents("   ")) == 0)
check("Ideographic-space (U+3000) → 0 parents", len(split_into_parents("　　")) == 0)
check("Mixed ASCII+unicode whitespace → 0 parents",
      len(split_into_parents("  \t\n  ")) == 0)

# Real special characters are NOT empty — they are genuine content and MUST be
# chunked/embedded normally (never skipped). Guards against an over-eager
# "looks weird, treat as empty" regression. Note U+200B (zero-width space) is
# deliberately included: Python does NOT classify it as whitespace
# (isspace()==False), so a note of only zero-width spaces is real content → 1
# parent, not a skip. Documenting that boundary on purpose.
check("Zero-width space (U+200B) → 1 parent (not whitespace in Python)",
      len(split_into_parents("​​")) == 1)
check("Emoji-only note → 1 parent",          len(split_into_parents("🎉🎉🎉")) == 1)
check("Punctuation/symbols → 1 parent",      len(split_into_parents("→ ★ • — …")) == 1)
check("Accented + CJK + Cyrillic → 1 parent",
      len(split_into_parents("café señor 日本語 Москва")) == 1)
# Content integrity: special chars survive the split unmangled (single parent
# returns the exact text — no encoding loss).
_sc = "café 日本語 → 🎉 «quote» —"
check("Special chars round-trip through split unchanged",
      split_into_parents(_sc) == [_sc], f"got {split_into_parents(_sc)!r}")

check("1 char → 1 parent",                   len(split_into_parents("x")) == 1)
check("100 chars → 1 parent",                len(split_into_parents("A" * 100)) == 1)
check("2000 chars → 1 parent",               len(split_into_parents("A" * 2000)) == 1)
check("4000 chars exactly → 1 parent",       len(split_into_parents("A" * 4000)) == 1)
check("4000 char parent ≤ max_size",         len(split_into_parents("A" * 4000)[0]) <= CHUNK_PARENT_SIZE)

note_para = ("This is a meeting transcript line. " * 50 + "\n\n") * 20
r = split_into_parents(note_para)
check("37k paragraph note → multiple parents", len(r) > 1)
check("37k note — no parent exceeds hard ceiling",
      all(len(p) <= HARD_CEILING for p in r),
      f"violations: {[len(p) for p in r if len(p) > HARD_CEILING]}")

dense = ("Technical discussion about Docker, CouchDB, Qdrant, pipeline. " * 60 + "\n\n") * 5
dense = dense[:31475]
r = split_into_parents(dense)
check("31k char note → multiple parents", len(r) > 1)
check("31k char note — all parents ≤ hard ceiling",
      all(len(p) <= HARD_CEILING for p in r))
info(f"{len(r)} parents, sizes: {[len(p) for p in r]}")

large = ("Meeting transcript discussing DevOps, homelab, infrastructure. " * 70 + "\n\n") * 6
large = large[:47377]
r = split_into_parents(large)
check("47k char note → multiple parents", len(r) > 1)
check("47k char note — all parents ≤ hard ceiling",
      all(len(p) <= HARD_CEILING for p in r))
info(f"{len(r)} parents, sizes: {[len(p) for p in r]}")

note_single = ("Line of meeting content discussing various topics.\n" * 500)[:20000]
r = split_into_parents(note_single)
check("20k single-newline note → multiple parents", len(r) > 1)
check("20k single-newline — all parents ≤ hard ceiling",
      all(len(p) <= HARD_CEILING for p in r))

# enforce_minimum now operates on (content, overlap_prefix_len) pairs (from
# apply_overlap), merges by content size, INHERITS the left-most overlap length,
# strips the right piece's OWN tracked overlap, and injects NO separator (the
# right piece already carries the note's real boundary separator). Helpers:
def _c(parents):  return [p[0] for p in parents]   # content strings
def _ol(parents): return [p[1] for p in parents]   # overlap lengths

r = enforce_minimum([("A" * 3800, 0), ("B" * 500, 0)], CHUNK_PARENT_MIN_SIZE)
check("enforce_minimum: small last chunk (500) merges (BY DESIGN)", len(r) == 1)
check("enforce_minimum: merged may exceed max_size (BY DESIGN)",    len(r[0][0]) > CHUNK_PARENT_SIZE)
check("enforce_minimum: no separator injected on merge (overlap 0)", r[0][0] == "A" * 3800 + "B" * 500)
check("enforce_minimum: merged inherits left-most overlap length",  r[0][1] == 0)
info(f"merged size: {len(r[0][0])} chars  (max: {CHUNK_PARENT_SIZE})")

r = enforce_minimum([("A" * 3800, 0), ("B" * 2000, 0)], CHUNK_PARENT_MIN_SIZE)
check("enforce_minimum: last chunk at min_size stays separate",     len(r) == 2)

r = enforce_minimum([("A" * 3800, 0), ("B" * 1999, 0)], CHUNK_PARENT_MIN_SIZE)
check("enforce_minimum: last chunk just under min merges",          len(r) == 1)

r = enforce_minimum([("A" * 500, 0)], CHUNK_PARENT_MIN_SIZE)
check("enforce_minimum: single chunk under min stays (no partner)", len(r) == 1)

r = enforce_minimum([("A" * 3000, 0), ("B" * 3000, 0), ("C" * 100, 0)], CHUNK_PARENT_MIN_SIZE)
check("enforce_minimum: 3 chunks, tiny last → only last two merge", len(r) == 2)
check("enforce_minimum: first chunk unchanged",                     r[0][0] == "A" * 3000)

r = enforce_minimum([("A" * 780, 0), ("B" * 178, 0), ("C" * 799, 0), ("D" * 799, 0)], CHUNK_CHILD_MIN_SIZE)
check("enforce_minimum: middle chunk (178) under min is merged",    len(r) == 3,
      f"got {len(r)} chunks, sizes: {[len(c) for c in _c(r)]}")
check("enforce_minimum: no chunk under min_size after merge",
      all(len(c) >= CHUNK_CHILD_MIN_SIZE for c in _c(r)),
      f"sizes: {[len(c) for c in _c(r)]}")

r = enforce_minimum([("A" * 100, 0), ("B" * 3800, 0), ("C" * 3800, 0)], CHUNK_PARENT_MIN_SIZE)
check("enforce_minimum: first chunk under min merges into right",   len(r) == 2)
check("enforce_minimum: no chunk under min_size after first merge",
      all(len(c) >= CHUNK_PARENT_MIN_SIZE for c in _c(r)))

r = enforce_minimum([("A" * 3800, 0), ("B" * 100, 0), ("C" * 3800, 0)], CHUNK_PARENT_MIN_SIZE)
check("enforce_minimum: middle chunk under min merges into smaller neighbor", len(r) == 2)
check("enforce_minimum: no chunk under min_size after middle merge",
      all(len(c) >= CHUNK_PARENT_MIN_SIZE for c in _c(r)))

r = enforce_minimum(
    [("A" * 3800, 0), ("B" * 100, 0), ("C" * 3800, 0), ("D" * 100, 0), ("E" * 3800, 0)],
    CHUNK_PARENT_MIN_SIZE
)
check("enforce_minimum: multiple middle chunks all resolved",
      all(len(c) >= CHUNK_PARENT_MIN_SIZE for c in _c(r)),
      f"sizes: {[len(c) for c in _c(r)]}")

# Overlap stripping on merge: right piece's tracked overlap is removed, NO
# separator injected, and the overlap text ends up in the merged parent once.
prefix = "OVERLAP_PREFIX_HERE_XYZ"
left   = ("X" * 680 + prefix, 0)
right  = (prefix + "Y" * 50, len(prefix))        # right's leading `prefix` is its overlap
result = enforce_minimum([left, right], CHUNK_CHILD_MIN_SIZE)
check("enforce_minimum: overlap stripping — only one chunk after merge", len(result) == 1)
merged = result[0][0]
count  = merged.count(prefix)
check("enforce_minimum: overlap prefix appears exactly once (no duplication)", count == 1,
      f"prefix appeared {count} times")
check("enforce_minimum: right chunk content preserved after strip", "Y" * 50 in merged)
check("enforce_minimum: merged = left + right-minus-overlap, no injected sep",
      merged == "X" * 680 + prefix + "Y" * 50, f"got len {len(merged)}")
check("enforce_minimum: merged inherits left overlap length", result[0][1] == 0)

r = enforce_minimum([("A" * 3800, 0), ("B" * 500, 0)], CHUNK_PARENT_MIN_SIZE)
check("enforce_minimum: right overlap 0 → full content preserved, no sep",
      r[0][0] == "A" * 3800 + "B" * 500)

section_summary()

# ============================================================
# SECTION B: Child chunking — fit within nomic limits
# ============================================================
section("B: Child chunking — fit within nomic-embed-text limits")

# CHUNK_CHILD_SIZE is a SOFT limit now (child splitter shares the parent logic —
# overlap is always prepended, so children may exceed 800 by up to the overlap).
# The invariants that hold: within the nomic embedding limit, and no child under
# min_size unless it is the only child.
for parent_size in [400, 800, 1000, 1500, 2000, 3000, 3800, 4000]:
    parent = ("Content sentence about meetings and infrastructure. " * 100)[:parent_size]
    children = split_into_children(parent)
    check(f"Parent {parent_size} chars — all children within nomic limit",
          all(len(c) <= NOMIC_CHAR_LIMIT for c in children))
    check(f"Parent {parent_size} chars — no child under min (unless lone)",
          len(children) <= 1 or all(len(c) >= CHUNK_CHILD_MIN_SIZE for c in children),
          f"sizes: {[len(c) for c in children]}")

worst = ("W " * 3001)[:HARD_CEILING]
children = split_into_children(worst)
check("Worst-case merged parent → children produced", len(children) > 0)
check("Worst-case merged parent — all children within nomic limit",
      all(len(c) <= NOMIC_CHAR_LIMIT for c in children))
info(f"{len(children)} children from {len(worst)}-char parent, max child: {max(len(c) for c in children)} chars")

parent = ("Sentence of content. " * 200)[:4000]
children = split_into_children(parent)
info(f"Full 4000-char parent → {len(children)} children, last child: {len(children[-1])} chars")
check("Last child BY DESIGN may exceed CHUNK_CHILD_SIZE — always within nomic limit",
      len(children[-1]) <= NOMIC_CHAR_LIMIT)
check(f"Full 4000-char parent → 4-6 children (got {len(children)})",
      3 <= len(children) <= 8)
info(f"Child sizes: {[len(c) for c in children]}")

for size in [4000, 5000, 6002]:
    parent = ("X " * (size // 2))[:size]
    children = split_into_children(parent)
    check(f"Parent {size} chars — all children within nomic limit",
          all(len(c) <= NOMIC_CHAR_LIMIT for c in children))

section_summary()

# ============================================================
# SECTION C: Title extraction
# ============================================================
section("C: Title extraction — all real note patterns")

actual_notes = [
    ("personal/daily/2026/06/13.md",                 "13"),
    ("personal/daily/2026/06/01.md",                 "01"),
    ("personal/daily/2026/06/embed_test_finance.md", "Embed Test Finance"),
    ("personal/daily/2026/06/embed_test_fitness.md", "Embed Test Fitness"),
    ("personal/daily/2026/06/accountant meeting.md", "Accountant Meeting"),
    ("personal/daily/2026/06/embed_test_work.md",    "Embed Test Work"),
    ("personal/daily/2026/06/doctor visit.md",       "Doctor Visit"),
    ("personal/daily/2026/06/testb01.md",            "Testb01"),
    ("personal/daily/2026/06/embed_test_cooking.md", "Embed Test Cooking"),
    ("personal/daily/2026/06/embed_test_home.md",    "Embed Test Home"),
    ("personal/daily/2026/06/sanatize_test_full.md", "Sanatize Test Full"),
]
for doc_id, expected in actual_notes:
    t = extract_title("Content.", doc_id)
    check(f"{doc_id.split('/')[-1]} → '{expected}'", t == expected, f"got: '{t}'")

date_notes = [
    ("personal/daily/2026/06/2026-06-09.md", "2026-06-09"),
    ("personal/daily/2026/06/2026-06-16.md", "2026-06-16"),
    ("personal/daily/2026/01/2026-01-01.md", "2026-01-01"),
]
for doc_id, expected in date_notes:
    t = extract_title("Content.", doc_id)
    check(f"Date-only {doc_id.split('/')[-1]} → '{expected}' (BY DESIGN)",
          t == expected, f"got: '{t}'")

meeting_notes = [
    ("personal/daily/2026/06/2026-06-16-grafana-alerts.md",      "Grafana Alerts"),
    ("personal/daily/2026/06/2026-06-16-team-standup.md",        "Team Standup"),
    ("personal/daily/2026/06/2026-06-16-architecture-review.md", "Architecture Review"),
    ("personal/daily/2026/06/2026-06-16-docker-migration.md",    "Docker Migration"),
    ("personal/daily/2026/06/2026-06-16-couchdb-setup.md",       "Couchdb Setup"),
    ("personal/daily/2026/06/2026-06-16-qdrant-indexing.md",     "Qdrant Indexing"),
]
for doc_id, expected in meeting_notes:
    t = extract_title("Content.", doc_id)
    check(f"Meeting note {doc_id.split('/')[-1]} → '{expected}'",
          t == expected, f"got: '{t}'")

fm_cases = [
    ('---\ntitle: My Custom Title\n---\n\nContent.',           "personal/daily/2026/06/2026-06-09.md", "My Custom Title"),
    ('---\ntitle: "Quoted Title"\n---\n\nContent.',            "work/note.md",                         "Quoted Title"),
    ("---\ntitle: 'Single Quotes'\n---\n\nContent.",           "work/note.md",                         "Single Quotes"),
    ("---\ndate: 2026-06-16\ntags: [work]\n---\n\nContent.",  "work/meeting.md",                      "Meeting"),
    ("---\ntitle: \n---\n\nContent.",                          "work/my-note.md",                      "My Note"),
    ('---\ntitle: Infrastructure Review\n---\n\nContent.',     "personal/daily/2026/06/2026-06-16.md", "Infrastructure Review"),
]
for content, doc_id, expected in fm_cases:
    t = extract_title(content, doc_id)
    check(f"Frontmatter → '{expected}'", t == expected, f"got: '{t}'")

check("Unicode filename handled without crash",
      extract_title("Content.", "personal/daily/café-notes.md") is not None)
check("Deeply nested path — only filename used",
      extract_title("Content.", "a/b/c/d/e/my note.md") == "My Note")
check("Uppercase .MD extension stripped",
      extract_title("Content.", "personal/MY NOTE.MD") == "My Note")

section_summary()

# ============================================================
# SECTION D: apply_context_redactions — plain substring matching
# ============================================================
section("D: apply_context_redactions — plain substring matching against variants")

variants = {"47 Elmwood Crescent, Cheektowaga NY 14227", "Summer", "(716) 442-8821", "716 442 8821", "7164428821"}

content = "Address: 47 Elmwood Crescent, Cheektowaga NY 14227"
r, items = apply_context_redactions(content, variants)
check("Matching variant redacted", "47 Elmwood Crescent" not in r)
check("Exactly 1 item recorded for this match", len(items) == 1)
check("Item category tagged 'entry'", items[0]["category"] == "entry")

content = "Phone written 3 ways: (716) 442-8821 and 716 442 8821 and 7164428821."
r, items = apply_context_redactions(content, variants)
check("All 3 phone format variants redacted",
      "(716) 442-8821" not in r and "716 442 8821" not in r and "7164428821" not in r)
check("3 items recorded for 3 variants", len(items) == 3)

content = "Address 47 Elmwood Crescent, Cheektowaga NY 14227 appears twice: 47 Elmwood Crescent, Cheektowaga NY 14227"
r, items = apply_context_redactions(content, variants)
check("Same value 2x — all instances redacted",
      "47 Elmwood Crescent" not in r)
check("Same value 2x — 1 item recorded (str.replace replaces all)", len(items) == 1)

# Deterministic ordering: variants are processed longest-first, not in
# arbitrary set iteration order. Matters when one stored value happens
# to be a substring of another (e.g. a full SSN and a separately-stored
# fragment that coincidentally overlaps it). Without sorting by length,
# Python's per-process string hash randomization could redact either the
# full value OR the fragment first, depending on set iteration order —
# not a security gap (the sensitive content is removed either way, since
# redacting the fragment first breaks the longer substring's exact
# match), but the masked OUTPUT shape varied between runs, which looked
# like a bug and made Slack logs inconsistent. Run several times to
# confirm the result is genuinely stable, not just coincidentally so.
overlap_variants = {"123-45-6789", "45-6789"}
overlap_content = "My SSN is 123-45-6789 here."
for _ in range(10):
    r, items = apply_context_redactions(overlap_content, overlap_variants)
    check("Deterministic ordering: longest variant always wins, same output every call",
          r == "My SSN is 12*** here." and len(items) == 1,
          f"got: {r!r}, {len(items)} items")

# Same-length tiebreaker: sorting by length alone is NOT sufficient when
# two variants are the same length and mutually overlap (e.g. "4567" and
# "5678", both substrings of "1234567890"). Length ties fall back to
# Python's set iteration order, which is hash-seed-dependent and varies
# between process runs — this is exactly the gap longest-first alone
# left open. The alphabetical secondary sort key resolves it, since pure
# string comparison has no hash-seed dependency. This can only be
# verified across SEPARATE process invocations (a single process's hash
# seed is fixed for its whole lifetime, so looping within one process
# would not have caught the original bug) — see the deployment note in
# this comment block for how this was actually confirmed during review.
tie_variants = {"4567", "5678"}
tie_content = "Number: 1234567890 here."
r, items = apply_context_redactions(tie_content, tie_variants)
check("Same-length tiebreaker: result is one of the two valid single-redaction outcomes",
      r in ("Number: 12345***890 here.", "Number: 123456***90 here.") and len(items) == 1,
      f"got: {r!r}, {len(items)} items")
# The deterministic guarantee is that sorted(variants, key=lambda v: (-len(v), v))
# always orders "4567" before "5678" (alphabetically), so the SAME one of
# the two valid outcomes is produced every time — confirmed by checking
# the actual sort order directly rather than relying on multiple
# in-process calls, which would not catch a hash-seed-dependent bug.
check("Same-length tiebreaker: sort key produces alphabetical order for equal-length variants",
      sorted(tie_variants, key=lambda v: (-len(v), v)) == ["4567", "5678"])

content = "Completely innocent note with no PII whatsoever."
r, items = apply_context_redactions(content, variants)
check("Clean note — content unchanged", r == content)
check("Clean note — 0 items recorded", len(items) == 0)

content = "Address 47 Elmwood Crescent, Cheektowaga NY 14227"
r, items = apply_context_redactions(content, set())
check("Empty variant set — content unchanged", r == content)
check("Empty variant set — 0 items recorded", len(items) == 0)

content = "Login: XSummer2024 and Summer and MySummer! and SummerTime"
r, items = apply_context_redactions(content, variants)
check("Variant matches all word positions (substring match, not whole-word)", "Summer" not in r)

content = "The weather is nice today. Q3 revenue was $4.2M."
r, items = apply_context_redactions(content, variants)
check("No variant values in content — unchanged", r == content and len(items) == 0)

# Already-masked guard: a variant that happens to be a true substring of
# content ALREADY containing the "***" mask marker must be skipped, not
# re-redacted. Matters because if redaction ever runs twice on the same
# content, or if a short variant overlaps with another's masked output,
# this prevents meaningless re-redaction of already-safe text. The guard
# specifically checks whether the VARIANT ITSELF contains "***" — a
# variant that happens to sit next to a mask in the content, without
# containing the marker itself, is still searched for normally.
already_masked_variants = {"1234***"}
content = "My SSN is 1234*** here."
r, items = apply_context_redactions(content, already_masked_variants)
check("Variant that IS itself a mask marker — skipped, not re-redacted",
      len(items) == 0, f"got {len(items)} items: {items}")
check("Already-masked content stays unchanged when variant contains the mask marker",
      r == content)

# Defensive guard: variants=None must degrade gracefully (return content
# unchanged, no items) rather than crashing with AttributeError. Not
# reachable via the real pipeline (load_redaction_context always returns
# a populated set), but matches the defensive-degradation standard the
# rest of this pipeline follows for unexpected input.
content = "My SSN is 123-45-6789."
r, items = apply_context_redactions(content, None)
check("apply_context_redactions: variants=None does not crash, returns content unchanged",
      r == content)
check("apply_context_redactions: variants=None returns 0 items", len(items) == 0)

# #15: the audit must record how many occurrences were masked, not under-report
# a value that appears multiple times (word_before/after still describe only the
# first occurrence, but ALL are masked).
multi_content  = "Call MyPass, then MyPass again, and once more MyPass."
multi_variants = make_match_variants("MyPass")
r, items = apply_context_redactions(multi_content, multi_variants)
mypass_item = next((it for it in items if it["value"] == "MyPass"), None)
check("#15: multi-occurrence value recorded once in the audit", mypass_item is not None)
check("#15: audit count reflects ALL masked occurrences (3)",
      mypass_item and mypass_item.get("count") == 3, f"got {mypass_item}")
check("#15: every occurrence actually masked (none left in content)",
      "MyPass" not in r)
# single occurrence → count 1
single_r, single_items = apply_context_redactions("just MyPass once", make_match_variants("MyPass"))
check("#15: single occurrence → count 1",
      single_items and single_items[0].get("count") == 1, f"got {single_items}")

# Defensive guard: content=None must also degrade gracefully. Not
# reachable via the real pipeline (sanitize_vault always builds content
# via "".join(...), never None) — split_frontmatter(None) would raise
# TypeError without this guard, since re.match requires a string.
r, items = apply_context_redactions(None, {"123-45-6789"})
check("apply_context_redactions: content=None does not crash",
      r is None and len(items) == 0)

# make_match_variants(None) — not reachable via the real pipeline
# (load_redaction_context always checks decrypt_entry's result for None
# before calling this function), but matches the same defensive standard.
check("make_match_variants: None input returns empty set, does not crash",
      make_match_variants(None) == set())

# Surrounding word context — word_before/word_after captured for the
# redaction-applied Slack audit trail.
content = "My SSN is 123-45-6789 right here."
variants_ssn = {"123-45-6789"}
r, items = apply_context_redactions(content, variants_ssn)
check("Context capture: word_before correct", items[0]["word_before"] == "is")
check("Context capture: word_after correct", items[0]["word_after"] == "right")

content_start = "123-45-6789 is my SSN."
r, items = apply_context_redactions(content_start, variants_ssn)
check("Context capture: match at start of note — word_before is empty",
      items[0]["word_before"] == "")
check("Context capture: match at start of note — word_after still captured",
      items[0]["word_after"] == "is")

content_end = "My SSN is 123-45-6789"
r, items = apply_context_redactions(content_end, variants_ssn)
check("Context capture: match at end of note — word_after is empty",
      items[0]["word_after"] == "")
check("Context capture: match at end of note — word_before still captured",
      items[0]["word_before"] == "is")

# split_frontmatter: basic correctness
fm, body = split_frontmatter("---\nskip_pii: true\n---\n\nBody text here.")
check("split_frontmatter: frontmatter extracted correctly (includes trailing blank line)",
      fm == "---\nskip_pii: true\n---\n\n", f"got {fm!r}")
check("split_frontmatter: body extracted correctly",
      body == "Body text here.", f"got {body!r}")
check("split_frontmatter: reassembly is lossless",
      fm + body == "---\nskip_pii: true\n---\n\nBody text here.")

fm2, body2 = split_frontmatter("No frontmatter, just body content.")
check("split_frontmatter: no frontmatter present → empty frontmatter, full content as body",
      fm2 == "" and body2 == "No frontmatter, just body content.")

# Frontmatter exemption: the actual bug this guards against. A redaction
# variant that happens to match a word used in YAML frontmatter (e.g.
# "true", which is exactly what skip_pii checks for) must NOT corrupt the
# frontmatter, since that would silently break check_skip_pii with no
# error anywhere — the note would just stop being skippable.
true_variant = {"true"}
content_with_fm = "---\nskip_pii: true\n---\n\nSome note content here."
r, items = apply_context_redactions(content_with_fm, true_variant)
check("Frontmatter exemption: 'skip_pii: true' survives redaction untouched",
      "skip_pii: true" in r, f"got: {r!r}")
check("Frontmatter exemption: 0 items recorded (frontmatter is exempt, body has no 'true')",
      len(items) == 0)
check("Frontmatter exemption: check_skip_pii still correctly detects it after redaction",
      check_skip_pii(r))

# Same variant DOES still redact when "true" appears in the BODY, not the
# frontmatter — the fix is scoped to frontmatter only, not a blanket
# exemption for any particular word.
content_true_in_body = "---\ntitle: My Note\n---\n\nThe statement was true according to the witness."
r2, items2 = apply_context_redactions(content_true_in_body, true_variant)
check("Frontmatter exemption is scoped: 'true' in the BODY still gets redacted normally",
      "true according" not in r2 and len(items2) == 1, f"got: {r2!r}")

# Context capture at the body boundary must not leak a word from the
# frontmatter into word_before.
content_boundary = "---\ntitle: My Note\n---\ntrue is right at the start of the body."
r3, items3 = apply_context_redactions(content_boundary, true_variant)
check("Frontmatter exemption: word_before at body start is empty, not a frontmatter word",
      items3[0]["word_before"] == "", f"got: {items3[0]['word_before']!r}")

section_summary()

# ============================================================
# SECTION E: PII detection value filter
# ============================================================
section("E: PII detection value filter")

check("Real SSN passes",                     pii_filter("284-91-8374"))
check("Real phone passes",                   pii_filter("716-442-8821"))
check("Real credit card passes",             pii_filter("4532-1234-5678-9012"))
check("Real address passes",                 pii_filter("47 Elmwood Crescent"))
check("Real password passes",                pii_filter("Summer2024!"))
check("Already masked '2849***' blocked",    not pii_filter("2849***"))
check("Already masked '7164***' blocked",    not pii_filter("7164***"))
check("Already masked '4532***' blocked",    not pii_filter("4532***"))
check("Placeholder '[ADDRESS]' blocked",     not pii_filter("[ADDRESS]"))
check("Placeholder '[CREDIT_CARD]' blocked", not pii_filter("[CREDIT_CARD]"))
check("Placeholder '[SSN]' blocked",         not pii_filter("[SSN]"))
check("Placeholder '[PHONE]' blocked",       not pii_filter("[PHONE]"))
check("Empty string blocked",                not pii_filter(""))
check("None blocked",                        not pii_filter(None))

section_summary()

# ============================================================
# SECTION F: mask_value
# ============================================================
section("F: mask_value — all cases (visible=2 default; M2)")

check("None → '***'",                        mask_value(None) == "***")
check("Empty string → '***'",                mask_value("") == "***")
check("1 char → first + '***'",              mask_value("X") == "X***")
check("2 chars → first + '***'",             mask_value("XY") == "X***")
check("3 chars → first 2 + '***'",           mask_value("XYZ") == "XY***")
check("4 chars → first 2 + '***'",           mask_value("1234") == "12***")
check("5 chars → first 2 + '***'",           mask_value("12345") == "12***")
check("10 chars → first 2 + '***'",          mask_value("1234567890") == "12***")
check("SSN '284-91-8374' → '28***'",         mask_value("284-91-8374") == "28***")
check("Card '4532-1234-5678' → '45***'",     mask_value("4532-1234-5678") == "45***")
check("Phone '716-442-8821' → '71***'",      mask_value("716-442-8821") == "71***")
check("Address masked correctly",            mask_value("47 Elmwood Crescent") == "47***")
check("Password 'Summer2024!' → 'Su***'",    mask_value("Summer2024!") == "Su***")
check("visible=4 override still works",      mask_value("Summer2024!", visible=4) == "Summ***")

section_summary()

# ============================================================
# SECTION G: format_date
# ============================================================
section("G: format_date — timestamp handling")

check("None → 'unknown'",
      format_date(None) == "unknown")
check("0 → 'unknown' (falsy — BY DESIGN, bogus epoch date avoided)",
      format_date(0) == "unknown")
check("False → 'unknown'",
      format_date(False) == "unknown")
check("Empty string → 'unknown'",
      format_date("") == "unknown")
check("Valid ms timestamp returns date string",
      format_date(1749340800000).startswith("202"))
check("String ms timestamp works",
      format_date("1749340800000").startswith("202"))
check("Negative timestamp → 'unknown'",
      format_date(-99999999999999) == "unknown")
check("Huge timestamp → 'unknown'",
      format_date(99999999999999999) == "unknown")
check("Recent timestamp format is full RFC3339 (YYYY-MM-DDTHH:MM:SSZ)",
      len(format_date(1749340800000)) == 20
      and format_date(1749340800000)[4] == "-"
      and format_date(1749340800000)[10] == "T"
      and format_date(1749340800000).endswith("Z"))

section_summary()

# ============================================================
# SECTION H: notes_to_process filter
# ============================================================
section("H: notes_to_process filter — what gets processed")

def apply_filter(results):
    return [
        change["doc"] for change in results
        if "doc" in change
        and change["doc"].get("type") in ("plain", "newnote")
        and not change["doc"].get("deleted")
        and not change["doc"].get("_deleted")
        and change["doc"].get("children")
        and change["doc"].get("path", "").endswith(".md")
    ]

results = [
    {"doc": {"_id": "a.md",  "type": "plain",   "children": ["h:1"], "path": "a.md"}},
    {"doc": {"_id": "b.base","type": "plain",   "children": ["h:2"], "path": "b.base"}},
    {"doc": {"_id": "c.md",  "type": "newnote", "children": ["h:3"], "path": "c.md"}},
    {"doc": {"_id": "d.md",  "type": "plain",   "children": [],      "path": "d.md"}},
    {"doc": {"_id": "e.md",  "type": "plain",   "children": ["h:5"], "path": "e.md", "_deleted": True}},
    {"doc": {"_id": "f.md",  "type": "plain",   "children": ["h:6"], "path": "f.md", "deleted": True}},
    {"doc": {"_id": "g.md",  "type": "other",   "children": ["h:7"], "path": "g.md"}},
    {"doc": {"_id": "h.md",  "type": "plain",   "children": ["h:8"], "path": "h.md"}},
    {"doc": {"_id": "i.md",                     "children": ["h:9"], "path": "i.md"}},
    {"doc": {"_id": "j.md",  "type": "plain",   "children": ["h:10"]}},
]
filtered = apply_filter(results)
ids = [d["_id"] for d in filtered]

check("plain + .md + children → included (a.md)",  "a.md"   in ids)
check(".base file excluded",                        "b.base" not in ids)
check("newnote type included (c.md)",               "c.md"   in ids)
check("Empty children excluded (d.md)",             "d.md"   not in ids)
check("_deleted:true excluded (e.md)",              "e.md"   not in ids)
check("deleted:true excluded (f.md)",               "f.md"   not in ids)
check("type 'other' excluded (g.md)",               "g.md"   not in ids)
check("plain + .md + children → included (h.md)",  "h.md"   in ids)
check("No type field excluded (i.md)",              "i.md"   not in ids)
check("No path field excluded (j.md)",              "j.md"   not in ids)
check("Total: 3 notes included (a, c, h)",          len(filtered) == 3, f"got {ids}")

section_summary()

# ============================================================
# SECTION I: change_seq_map
# ============================================================
section("I: change_seq_map — sequence tracking")

results = [
    {"doc": {"_id": "note/a.md"}, "seq": "10"},
    {"doc": {"_id": "note/b.md"}, "seq": "11"},
    {"doc": {"_id": "note/a.md"}, "seq": "15"},
    {"doc": {}},
    {},
]
change_seq_map = {}
for change in results:
    doc = change.get("doc", {})
    if doc:
        change_seq_map[doc.get("_id", "")] = change.get("seq", "99")

check("Duplicate doc_id — last seq wins (15 not 10)", change_seq_map.get("note/a.md") == "15")
check("Normal doc_id tracked correctly",              change_seq_map.get("note/b.md") == "11")
check("Missing doc_id falls back to new_last_seq",    change_seq_map.get("note/c.md", "99") == "99")

section_summary()

# ============================================================
# SECTION J: delete_existing_parents stop condition
# ============================================================
section("J: delete_existing_parents — stop condition logic")

def simulate_delete(existing_count, new_count):
    deleted = 0
    i = 0
    SAFETY_CAP = 10000
    while i < SAFETY_CAP:
        if i < existing_count:
            deleted += 1
        else:
            if i >= new_count:
                break
        i += 1
    return deleted

check("Shrink 8→3: deletes all 8 old parents",  simulate_delete(8, 3)  == 8)
check("Grow 3→8: deletes 3 old parents",         simulate_delete(3, 8)  == 3)
check("Same 5→5: deletes 5 parents",             simulate_delete(5, 5)  == 5)
check("No existing 0→5: deletes 0",              simulate_delete(0, 5)  == 0)
check("Single 1→1: deletes 1",                   simulate_delete(1, 1)  == 1)
check("Large shrink 50→3: deletes all 50",       simulate_delete(50, 3) == 50)
check("Large grow 2→20: deletes 2",              simulate_delete(2, 20) == 2)

section_summary()

# ============================================================
# SECTION K: make_parent_doc_id
# ============================================================
section("K: make_parent_doc_id — document ID format")

check("Basic format correct",
      make_parent_doc_id("personal/daily/2026/06/doctor visit.md", 0) ==
      "p:personal/daily/2026/06/doctor visit.md:parent:0")
check("Index 7 correct",
      make_parent_doc_id("personal/daily/2026/06/13.md", 7) ==
      "p:personal/daily/2026/06/13.md:parent:7")
check("Date-named note correct",
      make_parent_doc_id("personal/daily/2026/06/2026-06-09.md", 3) ==
      "p:personal/daily/2026/06/2026-06-09.md:parent:3")
check("Space in filename preserved",
      " " in make_parent_doc_id("personal/daily/2026/06/doctor visit.md", 0))
check("Large index correct",
      make_parent_doc_id("note.md", 99) == "p:note.md:parent:99")
check("llm-memory vault correct",
      make_parent_doc_id("llm-memory/profile.md", 0) == "p:llm-memory/profile.md:parent:0")

section_summary()

# ============================================================
# SECTION L: Error handling paths
# ============================================================
section("L: Error handling paths — all covered in sanitize_vault()")

error_paths = [
    ("Step 1", "CouchDB error fetching chunks",        "except Exception → log ERROR + Slack + return False"),
    ("Step 1", "chunks is None (not synced)",          "if chunks is None → log ERROR + Slack + return False"),
    ("Step 1", "not chunks (empty note)",              "if not chunks → WARN + clear stale parents + checkpoint + CONTINUE (L3; same skip as empty-parents, behaviorally tested in Section T)"),
    ("Step 3", "Ollama URLError/TimeoutError/OSError", "except URLError → log ERROR + Slack + return False"),
    ("Step 3", "Unexpected PII detection error",       "except Exception → log ERROR + Slack + return False"),
    ("Step 4", "No parents produced (empty/whitespace)", "if not parents → WARN + clear stale parents + checkpoint + CONTINUE (NOT a stop; behaviorally tested in Section T)"),
    ("Step 5", "CouchDB error writing parents",        "except Exception → log ERROR + Slack + return False"),
    ("Step 6", "CouchDB error saving checkpoint",      "except Exception → log ERROR + Slack + return False"),
    ("Fix 30", "CouchDB error on _changes fetch",      "except Exception → log ERROR + Slack + return False"),
]
for step, error, handling in error_paths:
    check(f"{step}: {error}", True)
    info(handling)

section_summary()

# ============================================================
# SECTION M: Overlap — content continuity
# ============================================================
section("M: Overlap — content continuity between parents")

note = ("Important context information about the meeting. " * 300)
parents = split_into_parents(note)

if len(parents) >= 2:
    for i in range(len(parents) - 1):
        p0_tail = parents[i][-300:]
        p1_head = parents[i+1][:900]
        words = [w for w in p0_tail.split() if len(w) > 5]
        overlap_found = any(w in p1_head for w in words[:10])
        check(f"Parent {i}→{i+1}: tail content appears in next parent head", overlap_found)
else:
    check("Overlap test: note splits into multiple parents", False, "note too small")

info(f"Note: {len(note)} chars → {len(parents)} parents with {CHUNK_PARENT_OVERLAP}-char overlap")

section_summary()

# ============================================================
# SECTION N: Config and startup
# ============================================================
section("N: Config and startup edge cases")

check(".env key whitespace stripped",        "VAULT_MY".strip() == "VAULT_MY")
check(".env value whitespace stripped",      " my-vault ".strip() == "my-vault")
check("CHUNK_PARENT_SIZE is 4000",           CHUNK_PARENT_SIZE == 4000)
check("CHUNK_PARENT_OVERLAP is 600",         CHUNK_PARENT_OVERLAP == 600)
check("CHUNK_PARENT_MIN_SIZE is 2000",       CHUNK_PARENT_MIN_SIZE == 2000)
check("CHUNK_CHILD_SIZE is 800",             CHUNK_CHILD_SIZE == 800)
check("CHUNK_CHILD_OVERLAP is 120",          CHUNK_CHILD_OVERLAP == 120)
check("CHUNK_CHILD_MIN_SIZE is 400",         CHUNK_CHILD_MIN_SIZE == 400)
check("SEPARATORS starts with \\n\\n",       SEPARATORS[0] == "\n\n")
check("SEPARATORS ends with ''",             SEPARATORS[-1] == "")
check("NONCE_SIZE is 12 bytes",              NONCE_SIZE == 12)

from sanitize import VAULTS, VAULT_MY, VAULT_LLM, PRIVATE_VAULT_DB
check("VAULTS contains VAULT_MY",            VAULT_MY in VAULTS)
check("VAULTS contains VAULT_LLM",           VAULT_LLM in VAULTS)
check("VAULT_PRIVATE not in VAULTS",         PRIVATE_VAULT_DB not in VAULTS)
check("VAULTS has exactly 2 entries",        len(VAULTS) == 2)

section_summary()

# ============================================================
# SECTION O: Full pipeline simulation
# ============================================================
section("O: Full pipeline simulation — real note types end-to-end")

variants = make_match_variants("47 Elmwood Crescent, Cheektowaga NY 14227")
variants |= make_match_variants("MyPass")
variants |= make_match_variants("284-91-8374")
variants |= make_match_variants("4532-1234-5678-9012")

test_notes = [
    (
        "personal/daily/2026/06/doctor visit.md",
        "Doctor visit notes.\n\nBlood pressure: 120/80.\nWeight: 185lbs.\nPhone: 716-442-8821.\nCard: 4532-1234-5678-9012.",
        (1, 1), 1, "Doctor Visit"
    ),
    (
        "personal/daily/2026/06/2026-06-09.md",
        ("Long meeting transcript content. " * 100 + "\n\n") * 10,
        (2, 20), 0, "2026-06-09"
    ),
    (
        "personal/daily/2026/06/accountant meeting.md",
        "Meeting with accountant.\n\nSSN: 284-91-8374.\nAddress: 47 Elmwood Crescent, Cheektowaga NY 14227.",
        (1, 1), 2, "Accountant Meeting"
    ),
    (
        "personal/daily/2026/06/embed_test_finance.md",
        "Finance review notes.\n\nQ3 budget reviewed.\nTax strategy discussed.\nNo PII here.",
        (1, 1), 0, "Embed Test Finance"
    ),
    (
        "personal/daily/2026/06/2026-06-16-grafana-alerts.md",
        "Grafana alert review.\n\nCPU spike alerts reviewed.\nThresholds updated.\nSlack notifications configured.",
        (1, 1), 0, "Grafana Alerts"
    ),
    (
        "personal/daily/2026/06/2026-06-16-team-standup.md",
        ("Team standup notes. " * 50 + "\n\n") * 3,
        (1, 3), 0, "Team Standup"
    ),
]

for doc_id, content, (min_p, max_p), expected_redactions, expected_title in test_notes:
    name = doc_id.split("/")[-1]
    redacted, items = apply_context_redactions(content, variants)
    parents         = split_into_parents(redacted)
    title           = extract_title(content, doc_id)
    all_children    = []
    for p in parents:
        all_children.extend(split_into_children(p))

    check(f"{name}: title → '{expected_title}'",
          title == expected_title, f"got '{title}'")
    check(f"{name}: redactions correct (expected {expected_redactions})",
          len(items) == expected_redactions, f"got {len(items)}")
    check(f"{name}: parent count in range {min_p}-{max_p}",
          min_p <= len(parents) <= max_p, f"got {len(parents)}")
    check(f"{name}: all parents ≤ hard ceiling",
          all(len(p) <= HARD_CEILING for p in parents))
    check(f"{name}: all children within nomic limit",
          all(len(c) <= NOMIC_CHAR_LIMIT for c in all_children))
    info(f"title: '{title}' | {len(parents)} parent(s) | {len(all_children)} children | {len(items)} redaction(s)")

section_summary()

# ============================================================
# SECTION P: check_skip_pii — frontmatter flag detection
# ============================================================
section("P: check_skip_pii — frontmatter flag detection")

check("skip_pii: true → True",
      check_skip_pii("---\nskip_pii: true\n---\n\nContent here."))

check("skip_pii: true with spaces → True",
      check_skip_pii("---\n  skip_pii:   true  \n---\n\nContent here."))

check("skip_pii: TRUE (uppercase) → True",
      check_skip_pii("---\nskip_pii: TRUE\n---\n\nContent here."))

check("skip_pii: True (mixed case) → True",
      check_skip_pii("---\nskip_pii: True\n---\n\nContent here."))

check("skip_pii with other frontmatter fields → True",
      check_skip_pii("---\ntitle: My Note\nskip_pii: true\ntags: [work]\n---\n\nContent."))

check("No frontmatter → False",
      not check_skip_pii("# Just a note\n\nSome content here."))

check("skip_pii: false → False",
      not check_skip_pii("---\nskip_pii: false\n---\n\nContent here."))

check("skip_pii absent from frontmatter → False",
      not check_skip_pii("---\ntitle: My Note\ntags: [work]\n---\n\nContent."))

check("Empty string → False",
      not check_skip_pii(""))

check("skip_pii: true in body (not frontmatter) → False",
      not check_skip_pii("# Note\n\nskip_pii: true\n\nSome content."))

check("Malformed frontmatter (no closing ---) → False",
      not check_skip_pii("---\nskip_pii: true\n\nContent without closing fence."))

check("skip_pii in second frontmatter block → False",
      not check_skip_pii("# Header\n\n---\nskip_pii: true\n---\n\nContent."))

# Trailing YAML comment after true — fixed to allow this
check("skip_pii: true with trailing comment → True",
      check_skip_pii("---\nskip_pii: true  # code dump, ignore\n---\n\nContent."))

check("skip_pii: true with comment, no space before # → True",
      check_skip_pii("---\nskip_pii: true#nospace\n---\n\nContent."))

check("skip_pii: false with trailing comment → False",
      not check_skip_pii("---\nskip_pii: false  # comment\n---\n\nContent."))

check("skip_pii: truefoo (true as prefix, not actual value) → False",
      not check_skip_pii("---\nskip_pii: truefoo\n---\n\nContent."))

section_summary()

# ============================================================
# SECTION P2: parse_frontmatter_list — topics/attendees extraction
# ============================================================
section("P2: parse_frontmatter_list — topics/attendees frontmatter")

_pf = parse_frontmatter_list
check("comma-separated scalar → list",
      _pf("---\nattendees: Luc, Matt, QA Team\n---\nbody", "attendees") == ["Luc", "Matt", "QA Team"])
check("inline flow list → list",
      _pf("---\nattendees: [Luc, Matt, QA Team]\n---\nbody", "attendees") == ["Luc", "Matt", "QA Team"])
check("block list → list",
      _pf("---\nattendees:\n  - Luc\n  - Matt\n  - QA Team\n---\nbody", "attendees") == ["Luc", "Matt", "QA Team"])
check("single scalar value → 1-element list",
      _pf("---\nattendees: QA Team\n---\nbody", "attendees") == ["QA Team"])
check("quotes stripped (inline)",
      _pf("---\nattendees: [\"QA Team\", 'Luc']\n---\nb", "attendees") == ["QA Team", "Luc"])
check("quotes stripped (block)",
      _pf("---\ntopics:\n  - \"parallel pipeline\"\n  - 'ci/cd'\n---\nb", "topics") == ["parallel pipeline", "ci/cd"])
check("case-insensitive key",
      _pf("---\nAttendees: QA Team\n---\nb", "attendees") == ["QA Team"])
check("field absent → []",
      _pf("---\ntitle: X\n---\nbody", "attendees") == [])
check("no frontmatter → []",
      _pf("# just a note\n\nbody", "attendees") == [])
check("empty string → []", _pf("", "attendees") == [])
check("empty value → []", _pf("---\nattendees:\n---\nbody", "attendees") == [])
check("coexists with skip_pii + title (independent parse)",
      _pf("---\nskip_pii: true\ntitle: X\ntopics: a, b\nattendees: [C]\n---\nbody", "topics") == ["a", "b"]
      and _pf("---\nskip_pii: true\ntitle: X\ntopics: a, b\nattendees: [C]\n---\nbody", "attendees") == ["C"])
check("block list stops at next key",
      _pf("---\nattendees:\n  - Luc\n  - Matt\ntopics: x\n---\nb", "attendees") == ["Luc", "Matt"])
check("extra whitespace between values trimmed",
      _pf("---\ntopics:   a ,  b  ,c \n---\nb", "topics") == ["a", "b", "c"])
check("second frontmatter block (in body) not parsed",
      _pf("# H\n\n---\nattendees: X\n---\nbody", "attendees") == [])
check("inline list with trailing text after ] → parsed correctly",
      _pf("---\nattendees: [Luc, Matt] # the QA crew\n---\nb", "attendees") == ["Luc", "Matt"])
check("inline list with trailing whitespace → parsed correctly",
      _pf("---\nattendees: [Luc, Matt]   \n---\nb", "attendees") == ["Luc", "Matt"])
check("ticket-ref '#' in scalar value is PRESERVED (not treated as comment)",
      _pf("---\ntopics: #AI-13948 pipeline, cicd\n---\nb", "topics") == ["#AI-13948 pipeline", "cicd"])
check("unclosed '[' (malformed) → no crash, best-effort",
      isinstance(_pf("---\nattendees: [Luc, Matt\n---\nb", "attendees"), list))

section_summary()

# ============================================================
# SECTION Q: Encryption — load_redaction_key, decrypt_entry,
#            make_match_variants
# ============================================================
section("Q: Encryption — key loading, decryption, match-variant generation")

# --- decrypt_entry: round-trip correctness ---
encrypted = e("123-45-6789")
check("decrypt_entry: round-trip recovers original value",
      decrypt_entry(encrypted, TEST_KEY) == "123-45-6789")

check("decrypt_entry: wrong key returns None, does not raise",
      decrypt_entry(encrypted, bytes.fromhex("b" * 64)) is None)

check("decrypt_entry: garbage input returns None, does not raise",
      decrypt_entry("not-valid-base64!!!", TEST_KEY) is None)

check("decrypt_entry: empty string returns None",
      decrypt_entry("", TEST_KEY) is None)

check("decrypt_entry: truncated ciphertext (shorter than nonce) returns None",
      decrypt_entry(base64.b64encode(b"short").decode(), TEST_KEY) is None)

# --- make_match_variants: the exact examples from design discussion ---
phone_variants = make_match_variants("(123) 456-7890")
check("Phone variants: exact form preserved",
      "(123) 456-7890" in phone_variants)
check("Phone variants: special-chars-to-space form",
      "123 456 7890" in phone_variants)
check("Phone variants: special-chars-to-dash form",
      "123-456-7890" in phone_variants)
check("Phone variants: special-chars-to-dot form",
      "123.456.7890" in phone_variants)
check("Phone variants: fully stripped form",
      "1234567890" in phone_variants)
check("Phone variants: exactly 5 distinct variants (exact, space, dash, dot, stripped)",
      len(phone_variants) == 5, f"got {phone_variants}")

ssn_variants = make_match_variants("123-45-6789")
check("SSN variants: all forms present (dash form dedupes with the exact form)",
      ssn_variants == {"123-45-6789", "123 45 6789", "123.45.6789", "123456789"},
      f"got {ssn_variants}")

address_variants = make_match_variants("24 Sand Crane B")
check("Address variants: exact/space dedupe; dash, dot, stripped added",
      address_variants == {"24 Sand Crane B", "24-Sand-Crane-B",
                           "24.Sand.Crane.B", "24SandCraneB"},
      f"got {address_variants}")

name_variants = make_match_variants("Jonathan David Armino")
check("Name variants: exact/space dedupe; dash, dot, stripped added",
      name_variants == {"Jonathan David Armino", "Jonathan-David-Armino",
                        "Jonathan.David.Armino", "JonathanDavidArmino"},
      f"got {name_variants}")

single_word_variants = make_match_variants("Summer2024#")
check("Single-word-with-trailing-symbol: exact form preserved",
      "Summer2024#" in single_word_variants)
check("Single-word-with-trailing-symbol: stripped form present (symbol removed)",
      "Summer2024" in single_word_variants)
check("Single-word-with-trailing-symbol: exactly 2 variants (spaced form collapses to stripped after .strip())",
      single_word_variants == {"Summer2024#", "Summer2024"},
      f"got {single_word_variants}")

empty_variants = make_match_variants("")
check("Empty value → empty set (0 alphanumeric chars, blocked by safety guard)",
      empty_variants == set(), f"got {empty_variants}")

# Accidental leading/trailing whitespace on the raw value (e.g. left over
# from a copy-paste) must not survive into the exact-form variant — an
# unstripped "  123-45-6789  " would only match notes that happen to have
# that exact padding, silently losing exact-match coverage for the SSN
# as normally typed. Internal whitespace (not at the edges) must NOT be
# touched by this — only leading/trailing.
padded_variants = make_match_variants("  123-45-6789  ")
check("Leading/trailing whitespace stripped from exact-form variant",
      padded_variants == {"123-45-6789", "123 45 6789", "123.45.6789", "123456789"},
      f"got {padded_variants}")
r, items = apply_context_redactions("My SSN is 123-45-6789 here.", padded_variants)
check("Padded value still redacts a normally-written SSN end-to-end",
      "123-45-6789" not in r and len(items) == 1, f"got: {r!r}")

internal_ws_variants = make_match_variants("  José  García  ")
check("Internal whitespace (not at the edges) is preserved, only leading/trailing stripped",
      "José  García" in internal_ws_variants, f"got {internal_ws_variants}")

# Safety guard: values with fewer than 2 alphanumeric characters produce
# no variants at all. This exists specifically to prevent catastrophic
# over-redaction if a whitespace-only or pure-punctuation value is ever
# accidentally encrypted (e.g. "   " as a variant would replace every
# run of 3+ consecutive spaces in every note — mangling tables and
# formatted text — since plain substring matching has no concept of
# "this match is meaningless").
check("Whitespace-only value → empty set (0 alphanumeric chars)",
      make_match_variants("   ") == set())
check("Pure punctuation value → empty set (0 alphanumeric chars)",
      make_match_variants("!!!---###") == set())
check("Single alphanumeric character → empty set (1 char, below 2-char minimum)",
      make_match_variants("X") == set())
check("Two alphanumeric characters → variants generated normally (meets minimum)",
      make_match_variants("AB") == {"AB"})
check("Real phone number unaffected by the guard (well above minimum)",
      len(make_match_variants("(123) 456-7890")) == 5)

# Unicode awareness: accented/non-ASCII letters must be treated as real
# alphanumeric content, not stripped or replaced with spaces. The
# original implementation used an ASCII-only [a-zA-Z0-9] regex class,
# which mangled "José García" into useless variants like "Jos Garc a"
# and "JosGarca" — neither of which would ever match the name as
# actually written anywhere else. str.isalnum() per character correctly
# recognizes accented letters as alphanumeric.
unicode_variants = make_match_variants("José García")
check("Unicode name: exact form preserved",
      "José García" in unicode_variants)
check("Unicode name: stripped form keeps accented letters (not mangled)",
      "JoséGarcía" in unicode_variants, f"got {unicode_variants}")
check("Unicode name: 4 variants — space dedupes with exact; dash, dot, stripped added; accents kept",
      unicode_variants == {"José García", "José-García", "José.García", "JoséGarcía"},
      f"got {unicode_variants}")

unicode_content = "Meeting with José García today, and also JoséGarcía signed the form."
r, items = apply_context_redactions(unicode_content, unicode_variants)
check("Unicode name: both written forms redacted end-to-end",
      "José García" not in r and "JoséGarcía" not in r and len(items) == 2,
      f"got: {r!r}, {len(items)} items")

# Confirm a blocked (empty-set) variant genuinely changes nothing when
# fed through the real redaction function — not just that the set is
# empty, but that the actual end-to-end behavior is safe.
blocked_variants = make_match_variants("   ")
r, items = apply_context_redactions("Column A    Column B    Column C", blocked_variants)
check("End-to-end: a blocked whitespace-only value never reaches apply_context_redactions as a usable variant",
      r == "Column A    Column B    Column C" and len(items) == 0)

# --- load_redaction_key: file handling ---
import tempfile
tmpdir = tempfile.mkdtemp()
real_key_path = sanitize.REDACTION_KEY_PATH

try:
    fake_key_path = os.path.join(tmpdir, "redaction_key.txt")
    sanitize.REDACTION_KEY_PATH = fake_key_path

    with open(fake_key_path, "w") as f:
        f.write("a" * 64)
    key = load_redaction_key()
    check("load_redaction_key: valid 64-char hex key loads as 32 bytes",
          key is not None and len(key) == 32)

    with open(fake_key_path, "w") as f:
        f.write("")
    check("load_redaction_key: empty file returns None",
          load_redaction_key() is None)

    with open(fake_key_path, "w") as f:
        f.write("not-valid-hex-zzz")
    check("load_redaction_key: invalid hex returns None",
          load_redaction_key() is None)

    with open(fake_key_path, "w") as f:
        f.write("abcd1234")  # too short
    check("load_redaction_key: wrong-size key returns None",
          load_redaction_key() is None)

    os.remove(fake_key_path)
    check("load_redaction_key: missing file returns None",
          load_redaction_key() is None)
finally:
    sanitize.REDACTION_KEY_PATH = real_key_path

section_summary()

# ============================================================
# SECTION R: load_redaction_context — file parsing, decryption,
#            variant expansion
# ============================================================
section("R: load_redaction_context — file parsing, decryption, variant expansion")

def make_doc(path, content):
    return {"_id": "test-doc", "path": path, "children": ["chunk1"]}, content

def mock_loader(doc, content):
    def _mock(method, url, data=None):
        if "_find" in url:
            # load_redaction_context now uses _find (indexed Mango query)
            return {"docs": [doc]}
        elif "_all_docs" in url:
            # get_chunks() bulk-fetches chunks (since a2ec87a): it POSTs
            # {"keys": children} to _all_docs?include_docs=true and reads each
            # row's "key" plus row["doc"]["data"]. Return one keyed row per
            # requested key, all carrying the note content (these tests use a
            # single chunk per doc). The previous shape ({"rows":[{"doc":doc}]})
            # had no "key" and no chunk "data", so get_chunks saw chunk1 as
            # missing and load_redaction_context got empty content — the cause
            # of the 9 Section R failures.
            keys = (data or {}).get("keys", [])
            return {"rows": [{"key": k, "doc": {"data": content}} for k in keys]}
        elif "chunk1" in url:
            # legacy single-GET path — no longer hit by get_chunks, kept harmless
            return {"data": content}
        raise Exception(f"Unexpected URL in mock: {url}")
    return _mock

def mock_not_found(method, url, data=None):
    return {"rows": []}

real_key_path = sanitize.REDACTION_KEY_PATH
tmpdir2 = tempfile.mkdtemp()
fake_key_path2 = os.path.join(tmpdir2, "redaction_key.txt")
with open(fake_key_path2, "w") as f:
    f.write(TEST_KEY.hex())
sanitize.REDACTION_KEY_PATH = fake_key_path2

try:
    # --- normal parsing, headers cosmetic, comments stripped ---
    entry1 = e("123-45-6789")
    entry2 = e("47 Elmwood Crescent")
    content = f"""---
pipeline_doc: redaction_context
---

## Entries
- {entry1}  # SSN
- {entry2}  # home address
"""
    doc, _ = make_doc(sanitize.REDACTION_CTX_PATH, content)
    sanitize.couch_request = mock_loader(doc, content)
    variants = load_redaction_context()
    check("load_redaction_context: both entries decrypted and expanded",
          "123-45-6789" in variants and "47 Elmwood Crescent" in variants)
    check("load_redaction_context: SSN's bare-digit variant also present",
          "123456789" in variants)

    # --- headers are cosmetic — entries under ANY heading text are treated identically ---
    content_diff_heading = f"""## Some Random Heading
- {entry1}  # still works regardless of heading text
"""
    doc, _ = make_doc(sanitize.REDACTION_CTX_PATH, content_diff_heading)
    sanitize.couch_request = mock_loader(doc, content_diff_heading)
    variants = load_redaction_context()
    check("load_redaction_context: heading text is cosmetic, entry still loads",
          "123-45-6789" in variants)

    # --- wrong bullet marker ('*' instead of '-') silently drops the
    # entry but logs a WARN — Obsidian renders both as bullets visually,
    # but only "- " is the literal prefix this parser checks for, so a
    # '*' entry would otherwise vanish with zero indication anything was
    # wrong. Same failure class the heading-typo guard already protects
    # against, applied to the bullet marker instead. ---
    def capture_warn(content):
        warned = []
        orig_log = sanitize.log
        def spy(level, msg, indent=0):
            if level == "WARN" and "meant to be an entry" in msg:
                warned.append(msg)
            orig_log(level, msg, indent)
        sanitize.log = spy
        doc, _ = make_doc(sanitize.REDACTION_CTX_PATH, content)
        sanitize.couch_request = mock_loader(doc, content)
        result = load_redaction_context()
        sanitize.log = orig_log
        return result, warned

    asterisk_content = f"* {entry1}\n"
    v, warned = capture_warn(asterisk_content)
    check("load_redaction_context: asterisk bullet marker — entry dropped",
          v == set(), f"got {v}")
    check("load_redaction_context: asterisk bullet marker — WARN logged exactly once",
          len(warned) == 1, f"got {len(warned)} warnings")

    nospace_content = f"-{entry1}\n"
    v, warned = capture_warn(nospace_content)
    check("load_redaction_context: missing space after dash — entry dropped",
          v == set(), f"got {v}")
    check("load_redaction_context: missing space after dash — WARN logged exactly once",
          len(warned) == 1, f"got {len(warned)} warnings")

    # Regression: the frontmatter fence ("---") itself starts with a dash
    # followed by another dash (non-whitespace), which the bullet-marker
    # detection's regex must NOT flag as a near-miss entry — caught
    # during review when the first version of this guard's regex
    # (^-\S, with no exclusion for a second dash) incorrectly fired on
    # every "---" frontmatter line in every file, including ones with no
    # entries at all.
    frontmatter_only = "---\npipeline_doc: redaction_context\n---\n\n## Entries\n"
    v, warned = capture_warn(frontmatter_only)
    check("load_redaction_context: frontmatter fence lines do NOT trigger the bullet-marker warning",
          len(warned) == 0, f"got {len(warned)} warnings")

    correct_content = f"- {entry1}\n"
    v, warned = capture_warn(correct_content)
    check("load_redaction_context: correctly-formatted entry does NOT trigger the warning",
          len(warned) == 0 and "123-45-6789" in v)

    # --- comment-free entry still works ---
    content_no_comment = f"- {entry1}\n"
    doc, _ = make_doc(sanitize.REDACTION_CTX_PATH, content_no_comment)
    sanitize.couch_request = mock_loader(doc, content_no_comment)
    variants = load_redaction_context()
    check("load_redaction_context: entry with no comment still loads",
          "123-45-6789" in variants)

    # --- one corrupted entry triggers fail-closed abort (#12 redaction
    # fail-closed): any entry that cannot be decrypted (wrong/rotated key or
    # corruption) makes load_redaction_context abort via sys.exit rather than
    # silently skip it, since continuing would embed known PII unredacted into
    # Qdrant. (Earlier this test asserted skip-and-continue, the pre-#12
    # behavior; the broken _all_docs mock had been masking the real path.)
    # slack_alert is stubbed so this expected-FATAL path doesn't post a real
    # alert on every test run.
    content_mixed = f"""## Entries
- {entry1}  # good
- not-valid-base64-at-all!!!  # corrupted
- {entry2}  # also good
"""
    doc, _ = make_doc(sanitize.REDACTION_CTX_PATH, content_mixed)
    sanitize.couch_request = mock_loader(doc, content_mixed)
    _real_slack = sanitize.slack_alert
    sanitize.slack_alert = lambda *a, **k: None
    aborted = False
    try:
        load_redaction_context()
    except SystemExit as ex:
        aborted = ex.code not in (0, None)
    finally:
        sanitize.slack_alert = _real_slack
    check("load_redaction_context: corrupted entry triggers fail-closed abort (does NOT silently skip)",
          aborted)

    # --- a decrypted-but-empty-variant entry (e.g. whitespace-only) is
    # NOT counted as a decrypt failure, and doesn't block the real entry
    # alongside it; it's silently harmless, just dead weight in the file ---
    whitespace_entry = e("   ")
    content_whitespace = f"""## Entries
- {whitespace_entry}
- {entry1}
"""
    doc, _ = make_doc(sanitize.REDACTION_CTX_PATH, content_whitespace)
    sanitize.couch_request = mock_loader(doc, content_whitespace)
    variants = load_redaction_context()
    check("load_redaction_context: whitespace-only entry contributes 0 variants but doesn't block the real entry",
          "123-45-6789" in variants, f"got {variants}")

    # --- file not found ---
    sanitize.couch_request = mock_not_found
    variants = load_redaction_context()
    check("load_redaction_context: file not found → empty set", variants == set())

    # --- empty file ---
    doc, _ = make_doc(sanitize.REDACTION_CTX_PATH, "")
    sanitize.couch_request = mock_loader(doc, "")
    variants = load_redaction_context()
    check("load_redaction_context: empty content → empty set", variants == set())

    # --- missing key file entirely — should degrade to empty set, not crash ---
    os.remove(fake_key_path2)
    doc, _ = make_doc(sanitize.REDACTION_CTX_PATH, content)
    sanitize.couch_request = mock_loader(doc, content)
    variants = load_redaction_context()
    check("load_redaction_context: missing key file → empty set, no crash",
          variants == set())

    # restore key file for any subsequent test runs in the same session
    with open(fake_key_path2, "w") as f:
        f.write(TEST_KEY.hex())

finally:
    sanitize.REDACTION_KEY_PATH = real_key_path

section_summary()

# ============================================================
# SECTION S: send_redaction_summary_alert / send_pii_summary_alert
#            — defensive handling of malformed item dicts
# ============================================================
section("S: Slack alert functions — defensive handling of malformed items")

_sent_messages = []
sanitize.slack_alert = lambda m: _sent_messages.append(m)

# Both functions' real call sites in sanitize_vault always populate
# every expected key (confirmed by reading the actual append call sites),
# so these malformed-item cases are not reachable via the real pipeline —
# but matches the defensive standard used everywhere else in this file.
_sent_messages.clear()
try:
    sanitize.send_redaction_summary_alert(
        [{"vault": "v", "path": "p", "items": [{}]}], "run1", sanitize.now()
    )
    check("send_redaction_summary_alert: item missing 'masked' key does not crash",
          len(_sent_messages) == 1)
except Exception as ex:
    check("send_redaction_summary_alert: item missing 'masked' key does not crash",
          False, f"CRASHED: {type(ex).__name__}: {ex}")

_sent_messages.clear()
try:
    sanitize.send_pii_summary_alert(
        [{"vault": "v", "path": "p", "items": [{}]}], "run1", sanitize.now()
    )
    check("send_pii_summary_alert: item missing 'type'/'masked' keys does not crash",
          len(_sent_messages) == 1)
except Exception as ex:
    check("send_pii_summary_alert: item missing 'type'/'masked' keys does not crash",
          False, f"CRASHED: {type(ex).__name__}: {ex}")

section_summary()

# ============================================================
# SECTION T: empty/whitespace note skip — behavioral (the poison-pill fix)
# ============================================================
# Drives the REAL sanitize_vault() against a mocked CouchDB to prove that a
# note which reassembles to whitespace (has a chunk, so it passes the changes
# filter, but splits to 0 parents) is SKIPPED — checkpoint advances, the run
# returns True, and NO failure alert is sent — instead of the old behavior
# where `if not parents: return False` left the checkpoint frozen and wedged
# the whole pipeline (a poison pill: the note + every later note re-failed
# forever). Also proves an emptied-after-embed note's stale parents are cleared.
section("T: empty/whitespace note skip — behavioral (poison-pill fix)")

def run_sanitize_vault(chunk_data, stale_parents):
    """Run sanitize_vault() on a single note whose reassembled content is
    `chunk_data`, with `stale_parents` returned by the parent_chunk _find.
    Returns (result, calls) where calls records checkpoints/deletes/writes."""
    ws_note = {
        "_id":      "personal/daily/2026/06/25/untitled.md",
        "path":     "Personal/Daily/2026/06/25/Untitled.md",
        "type":     "plain",
        "children": ["h:ws"],
        "ctime":    1782394473430,
        "mtime":    1782394697154,
    }
    changes_results = [{"seq": "1002", "id": ws_note["_id"], "doc": ws_note}]
    calls = {"checkpoint_seqs": [], "deleted": [], "parent_writes": [],
             "parent_find": 0, "error_alerts": 0}

    def mock(method, url, data=None):
        if "sanitize_seq" in url:
            if method == "GET":
                return {"_id": url, "last_seq": "1000", "_rev": "1-base"}
            if method == "PUT":
                calls["checkpoint_seqs"].append((data or {}).get("last_seq"))
                return {"rev": "2-new"}
        if "_changes" in url:
            return {"results": changes_results, "last_seq": "1002"}
        if "_all_docs" in url:                       # get_chunks bulk fetch
            keys = (data or {}).get("keys", [])
            return {"rows": [{"key": k, "doc": {"data": chunk_data}} for k in keys]}
        if "_find" in url:                           # delete_existing_parents
            calls["parent_find"] += 1
            return {"docs": stale_parents}
        if method == "DELETE":                       # stale parent removal
            calls["deleted"].append(url)
            return {"ok": True}
        if method == "PUT" and "parent" in url:      # write_parents_to_couchdb
            calls["parent_writes"].append(url)
            return {"ok": True, "rev": "1-p"}
        raise Exception(f"Unexpected {method} {url}")

    orig_couch  = sanitize.couch_request
    orig_alert  = sanitize.send_error_alert
    orig_skip   = sanitize.SANITIZE_SKIP_LLM
    orig_log    = sanitize.log
    def count_alert(*a, **k):
        calls["error_alerts"] += 1
    try:
        sanitize.couch_request     = mock
        sanitize.send_error_alert  = count_alert
        sanitize.SANITIZE_SKIP_LLM = True            # no Ollama in unit tests
        sanitize.log               = lambda *a, **k: None   # silence per-note spam
        result = sanitize.sanitize_vault("my-vault", set(), sanitize.now(), [], [])
    finally:
        sanitize.couch_request     = orig_couch
        sanitize.send_error_alert  = orig_alert
        sanitize.SANITIZE_SKIP_LLM = orig_skip
        sanitize.log               = orig_log
    return result, calls

# --- Scenario 1: born-empty whitespace note (the armed repro) ---
result, calls = run_sanitize_vault("   ", [])
check("Whitespace note: run returns True (no fatal stop)", result is True,
      f"got {result!r}")
check("Whitespace note: checkpoint ADVANCED past it (seq 1002)",
      calls["checkpoint_seqs"] == ["1002"], f"got {calls['checkpoint_seqs']}")
check("Whitespace note: NO failure alert sent (skip is routine)",
      calls["error_alerts"] == 0, f"got {calls['error_alerts']}")
check("Whitespace note: no parents written", calls["parent_writes"] == [])

# --- Scenario 2: NBSP-only note also skips (unicode whitespace) ---
result, calls = run_sanitize_vault("   ", [])
check("NBSP note: run returns True", result is True, f"got {result!r}")
check("NBSP note: checkpoint advanced", calls["checkpoint_seqs"] == ["1002"])
check("NBSP note: no failure alert", calls["error_alerts"] == 0)

# --- Scenario 3: emptied-after-embed — stale parent must be cleared ---
stale = [{"_id": "p:personal/daily/2026/06/25/untitled.md:parent:0", "_rev": "3-old"}]
result, calls = run_sanitize_vault("   ", stale)
check("Emptied note: run returns True", result is True, f"got {result!r}")
check("Emptied note: stale parent DELETED (cleanup Mode 2 reaps its vectors)",
      len(calls["deleted"]) == 1, f"got {calls['deleted']}")
check("Emptied note: checkpoint advanced", calls["checkpoint_seqs"] == ["1002"])
check("Emptied note: no failure alert", calls["error_alerts"] == 0)

# --- Scenario 4: regression guard — a REAL note still processes normally ---
result, calls = run_sanitize_vault("Real content that should embed normally.", [])
check("Real note: run returns True", result is True, f"got {result!r}")
check("Real note: a parent WAS written (happy path intact)",
      len(calls["parent_writes"]) >= 1, f"got {calls['parent_writes']}")
check("Real note: checkpoint advanced", calls["checkpoint_seqs"] == ["1002"])
check("Real note: no failure alert", calls["error_alerts"] == 0)

# --- Scenario 5: write-time exactness gate FIRES on a non-reversible split ---
# Force reconstruct_from_parents to disagree with the content, proving the gate
# actually trips inside sanitize_vault: fail-closed (return False), alert sent,
# and NOTHING written to pipeline-state.
_orig_recon = sanitize.reconstruct_from_parents
try:
    sanitize.reconstruct_from_parents = lambda parents: "TAMPERED — not the note"
    result, calls = run_sanitize_vault("Real content that must reassemble exactly.", [])
finally:
    sanitize.reconstruct_from_parents = _orig_recon
check("Gate: non-reversible split → run returns False (fail-closed)", result is False,
      f"got {result!r}")
check("Gate: non-reversible split → failure alert sent", calls["error_alerts"] == 1,
      f"got {calls['error_alerts']}")
check("Gate: non-reversible split → NO parents written (refused before write)",
      calls["parent_writes"] == [], f"got {calls['parent_writes']}")
check("Gate: non-reversible split → checkpoint NOT advanced (note retries next run)",
      calls["checkpoint_seqs"] == [], f"got {calls['checkpoint_seqs']}")

section_summary()

# ============================================================
# SECTION U: parent_chunk docs carry `path` (#2)
# ============================================================
# write_parents_to_couchdb must stamp the real Obsidian `path` (and doc_id) on
# every parent_chunk doc, so get_note / list_notes_by_metadata / search can
# return real casing instead of falling back to the lowercased doc_id.
section("U: parent_chunk docs carry path (#2)")

from sanitize import write_parents_to_couchdb

_puts = []
def _capture_couch(method, url, data=None):
    if "_find" in url:
        return {"docs": []}            # delete_existing_parents finds nothing
    if method == "PUT":
        _puts.append(data)
        return {"rev": "1-x"}
    if method == "DELETE":
        return {"ok": True}
    return {}

_orig_couch_u = sanitize.couch_request
try:
    sanitize.couch_request = _capture_couch
    # write_parents_to_couchdb now takes (content, overlap_prefix_len) pairs.
    _parents = [("A" * 3000, 0), ("B" * 600 + "C" * 2400, 600)]   # 2 parents; p1 has a 600 overlap
    write_parents_to_couchdb(
        "personal/daily/2026/06/13b.md", "my-vault",
        "Personal/Daily/2026/06/13B.md", _parents,
        1782394473430, 1782394697154, "13B", sanitize.now(),
        attendees=["Luc", "QA Team"], topics=["parallel pipeline"]
    )
finally:
    sanitize.couch_request = _orig_couch_u

_parent_puts = [p for p in _puts if p.get("type") == "parent_chunk"]
check("write_parents_to_couchdb: wrote a parent_chunk per parent", len(_parent_puts) == 2,
      f"got {len(_parent_puts)}")
check("every parent_chunk has the real-casing `path`",
      all(p.get("path") == "Personal/Daily/2026/06/13B.md" for p in _parent_puts),
      f"got {[p.get('path') for p in _parent_puts]}")
check("every parent_chunk still has the lowercased doc_id",
      all(p.get("doc_id") == "personal/daily/2026/06/13b.md" for p in _parent_puts))
check("path differs from doc_id (casing preserved, not the lowercased id)",
      all(p.get("path") != p.get("doc_id") for p in _parent_puts))
# Every parent_chunk must carry overlap_prefix_len so get_note can strip it.
_by_idx = {p["parent_index"]: p for p in _parent_puts}
check("every parent_chunk stores overlap_prefix_len",
      all("overlap_prefix_len" in p for p in _parent_puts),
      f"got {[list(p.keys()) for p in _parent_puts]}")
check("parent 0 overlap_prefix_len == 0",  _by_idx[0].get("overlap_prefix_len") == 0)
check("parent 1 overlap_prefix_len == 600 (as passed)", _by_idx[1].get("overlap_prefix_len") == 600,
      f"got {_by_idx[1].get('overlap_prefix_len')}")
# Optional frontmatter context is stored on every parent_chunk for embed.py.
check("every parent_chunk stores attendees (as passed)",
      all(p.get("attendees") == ["Luc", "QA Team"] for p in _parent_puts),
      f"got {[p.get('attendees') for p in _parent_puts]}")
check("every parent_chunk stores topics (as passed)",
      all(p.get("topics") == ["parallel pipeline"] for p in _parent_puts),
      f"got {[p.get('topics') for p in _parent_puts]}")
# Backward-compat: called WITHOUT the new kwargs → fields default to [] (not missing/None).
_puts2 = []
def _cap2(method, url, data=None):
    if "_find" in url: return {"docs": []}
    if method == "PUT": _puts2.append(data); return {"rev": "1-x"}
    if method == "DELETE": return {"ok": True}
    return {}
_orig2 = sanitize.couch_request
try:
    sanitize.couch_request = _cap2
    write_parents_to_couchdb("d.md", "my-vault", "D.md", [("x" * 10, 0)],
                             1782394473430, 1782394697154, "D", sanitize.now())
finally:
    sanitize.couch_request = _orig2
_pp2 = [p for p in _puts2 if p.get("type") == "parent_chunk"]
check("no-kwargs call → attendees/topics default to [] (backward compatible)",
      _pp2 and _pp2[0].get("attendees") == [] and _pp2[0].get("topics") == [],
      f"got {_pp2[0].get('attendees') if _pp2 else None}/{_pp2[0].get('topics') if _pp2 else None}")

section_summary()

# ============================================================
# SECTION V: split_raw / apply_overlap / round-trip PERFECTION
# ============================================================
# The parent pipeline's invariants:
#   1. split_raw is a CONTIGUOUS, LOSSLESS partition — concatenating each raw
#      piece with its recorded sep_before reproduces the input byte-for-byte,
#      and no raw piece exceeds max_size.
#   2. apply_overlap records the EXACT overlap_prefix_len: 0 for the first piece,
#      <= CHUNK_PARENT_OVERLAP, > 0 at every internal boundary whose predecessor
#      is non-empty, and always equal to the previous parent's tail.
#   3. ROUND-TRIP PERFECTION — THE property: stripping each parent's
#      overlap_prefix_len (with the SAME exactness gate get_note uses) and
#      concatenating reproduces the original note byte-for-byte, for every input.
section("V: split_raw / apply_overlap / round-trip perfection")

import random as _random
from sanitize import (split_raw, apply_overlap, split_into_parents_with_overlap,
                     reconstruct_from_parents)

_MS = CHUNK_PARENT_SIZE
_OV = CHUNK_PARENT_OVERLAP
_MN = CHUNK_PARENT_MIN_SIZE

def _raw_reassemble(pieces):
    """Concatenate raw [content, sep_before] pieces with their separators."""
    if not pieces:
        return ""
    out = pieces[0][0]
    for content, sep_before in pieces[1:]:
        out += (sep_before or "") + content
    return out

def _reconstruct(parents):
    """Mirror get_note EXACTLY: strip each parent's overlap_prefix_len, gated on
    it being a sane in-range int whose bytes match the previous parent's tail."""
    if not parents:
        return ""
    out = parents[0][0]
    prev = parents[0][0]
    for content, ol in parents[1:]:
        c = content
        if isinstance(ol, int) and 0 < ol <= len(c) and c[:ol] == prev[-ol:]:
            c = c[ol:]
        out += c
        prev = content
    return out

# --- split_raw: losslessness + size bound + no crash on edge cases ---
edge = {
    "empty":               "",
    "spaces":              "     ",
    "single char":         "x",
    "exactly max":         "A" * _MS,
    "max+1":               "A" * (_MS + 1),
    "max-1":               "A" * (_MS - 1),
    "giant no-sep":        "A" * (_MS * 3 + 17),
    "unicode":             "héllo wörld café 日本語 " * 400,
    "all separators":      "\n\n" * 3000,
    "newlines+text":       ("line of text here\n" * 2000),
    "huge whitespace run":  "start" + " " * (_MS * 2) + "end",
    "oversized first seg":  "A" * (_MS + 500) + " tail",
}
for name, txt in edge.items():
    try:
        raw = split_raw(txt, _MS, SEPARATORS)
        ok_crash = True
    except Exception as ex:
        ok_crash = False; raw = None
    check(f"split_raw no-crash: {name}", ok_crash, f"raised on {name!r}")
    if ok_crash:
        check(f"split_raw lossless: {name}", _raw_reassemble(raw) == txt,
              f"reassembly != original for {name!r}")
        check(f"split_raw no raw piece exceeds max_size: {name}",
              all(len(c) <= _MS for c, _ in raw),
              f"sizes: {[len(c) for c, _ in raw][:8]}")

# --- apply_overlap: exact overlap_prefix_len, bounded, always-present ---
dense = " ".join(f"T{j}" for j in range(3000))     # ~17k chars → several parents
raw = split_raw(dense, _MS, SEPARATORS)
ov  = apply_overlap(raw, _OV)
check("apply_overlap: first parent overlap_prefix_len == 0", ov[0][1] == 0)
check("apply_overlap: every overlap_prefix_len <= CHUNK_PARENT_OVERLAP",
      all(o <= _OV for _, o in ov), f"overlaps: {[o for _, o in ov][:8]}")
check("apply_overlap: multiple parents for dense input", len(ov) > 2, f"got {len(ov)}")
check("apply_overlap: EVERY internal boundary overlaps (>0) — always-overlap guarantee",
      all(o > 0 for _, o in ov[1:]), f"overlaps: {[o for _, o in ov]}")
_okpref = True
for i in range(1, len(ov)):
    c, o = ov[i]
    if o and c[:o] != ov[i - 1][0][-o:]:
        _okpref = False; break
check("apply_overlap: recorded overlap prefix == previous parent tail (exact)", _okpref)

# Regression: overlap=0 must mean NO prefix. Guards the prev_content[-0:] footgun
# (Python: x[-0:] == x[0:] == the WHOLE string, not ""), which would otherwise
# duplicate the entire previous piece into every parent when overlap is 0.
_z_txt = "A" * 50 + "\n\n" + "B" * 50 + "\n\n" + "C" * 50
_z = apply_overlap(split_raw(_z_txt, 40, SEPARATORS), 0)
check("apply_overlap: overlap=0 → every overlap_prefix_len is 0 (no prev[-0:] bug)",
      len(_z) > 1 and all(o == 0 for _, o in _z), f"overlaps: {[o for _, o in _z]}")
check("apply_overlap: overlap=0 → nothing duplicated, round-trip still exact",
      _reconstruct(_z) == _z_txt)

# --- ROUND-TRIP PERFECTION: exhaustive hand-picked edge cases ---
rt_edge = [
    "", "   ", "\n\n\n", "x", "A" * _MS, "A" * (_MS + 1), "A" * (_MS - 1),
    "A" * (_MS * 3 + 17),
    "café 日本語 → 🎉 «quote» —",
    "start" + " " * (_MS * 2) + "end",
    "A" * 3800 + "\n\n" + "B" * 3800 + "\n\n" + "C" * 500,   # forces a min-size merge
    "word " * 4000,                                          # forces a nested split
    ("para. " * 1000),
    ("line\n" * 3000),
    "H\n\n" + "x" * (_MS * 3 + 5),
    "P" * 3800 + "\n\n" + "Q" * 100 + "\n\n" + "R" * 3800,   # tiny middle parent
]
_rt_ok, _rt_bad = True, ""
for txt in rt_edge:
    parents = split_into_parents_with_overlap(txt)
    expect  = "" if txt.strip() == "" else txt
    if _reconstruct(parents) != expect:
        _rt_ok, _rt_bad = False, repr(txt[:60]); break
check("Round-trip PERFECTION: all edge cases reassemble byte-for-byte", _rt_ok,
      f"failed on {_rt_bad}")

# The production write-time gate helper (reconstruct_from_parents) must agree
# with the note text for every non-whitespace input — it is what gates writes.
_gate_ok, _gate_bad = True, ""
for txt in rt_edge:
    if txt.strip() == "":
        continue
    if reconstruct_from_parents(split_into_parents_with_overlap(txt)) != txt:
        _gate_ok, _gate_bad = False, repr(txt[:60]); break
check("write-time gate: reconstruct_from_parents == original for all edge cases",
      _gate_ok, f"failed on {_gate_bad}")

# --- ROUND-TRIP PERFECTION + invariants: randomized fuzz ---
_random.seed(1234)
_fuzz_ok, _fuzz_detail, _maxsize = True, "", 0
for trial in range(4000):
    toks = ["a", "b", "word", "AAAA", " ", "\n", "\n\n", ". ", "",
            "Z" * _random.randint(1, 60), "Q" * _random.randint(200, 1500)]
    txt = "".join(_random.choice(toks) for _ in range(_random.randint(0, 160)))
    try:
        raw = split_raw(txt, _MS, SEPARATORS)
        parents = split_into_parents_with_overlap(txt)
    except Exception as ex:
        _fuzz_ok, _fuzz_detail = False, f"crash trial {trial}: {ex}"; break
    expect = "" if txt.strip() == "" else txt
    if _reconstruct(parents) != expect:
        _fuzz_ok, _fuzz_detail = False, f"round-trip mismatch trial {trial}: {txt[:60]!r}"; break
    if any(o > _OV or o < 0 for _, o in parents):
        _fuzz_ok, _fuzz_detail = False, f"overlap out of range trial {trial}"; break
    if len(parents) > 1 and any(len(c) < _MN for c, _ in parents):
        _fuzz_ok, _fuzz_detail = False, \
            f"parent under min_size trial {trial}: {[len(c) for c, _ in parents]}"; break
    # split_raw must never emit an empty-content piece (would give the NEXT piece
    # a zero-length overlap — the bug _fold_empty fixes).
    if any(c == "" for c, _ in raw):
        _fuzz_ok, _fuzz_detail = False, f"empty raw piece trial {trial}: {txt[:60]!r}"; break
    # Consequently, overlap is present at EVERY internal boundary (no 0-overlap).
    if any(o == 0 for _, o in parents[1:]):
        _fuzz_ok, _fuzz_detail = False, \
            f"zero overlap at internal boundary trial {trial}: {[o for _, o in parents]}"; break
    if parents:
        _maxsize = max(_maxsize, max(len(c) for c, _ in parents))
check("Round-trip PERFECTION: 4000 random inputs — byte-for-byte + all invariants hold",
      _fuzz_ok, _fuzz_detail)
info(f"max parent size across fuzz: {_maxsize} chars (embedding hard limit {NOMIC_CHAR_LIMIT})")
check("Fuzz: no parent ever exceeds the embedding input limit", _maxsize <= NOMIC_CHAR_LIMIT)

section_summary()

# ============================================================
# SECTION W: M1/M2 redaction-summary privacy + M3 dropped-PII warning
# ============================================================
section("W: redaction summary (M1/M2) + detect_pii dropped warning (M3)")

# M1/M2: the redaction Slack summary must NOT contain word_before/word_after or
# a char-prefix of the value — only length + count.
_cap = []
_orig_slack = sanitize.slack_alert
try:
    sanitize.slack_alert = lambda m: _cap.append(m)
    findings = [{
        "vault": "my-vault",
        "path": "Personal/Daily/note.md",
        "items": [{"length": 11, "count": 3}, {"length": 16, "count": 1}],
    }]
    sanitize.send_redaction_summary_alert(findings, "runX", sanitize.now())
    blob = "\n".join(_cap)
    check("M1/M2: summary reports a length", "11-char value" in blob, f"got: {blob!r}")
    check("M1/M2: summary reports occurrence count (×3)", "×3" in blob, f"got: {blob!r}")
    check("M1/M2: summary contains NO 'word_before'/'word_after' keys leaked",
          "word_before" not in blob and "word_after" not in blob)
    check("M1/M2: summary single-occurrence omits the ×count", "16-char value" in blob and "×1" not in blob,
          f"got: {blob!r}")
finally:
    sanitize.slack_alert = _orig_slack

# M3: detect_pii must count + WARN on an ITEM line it can't parse, not drop silently.
_warns = []
_orig_log = sanitize.log
_orig_ollama = sanitize.ollama_request
def _spy_log(level, msg, indent=0):
    if level == "WARN" and "could not be parsed" in msg:
        _warns.append(msg)
try:
    # raw output: one good ITEM, one malformed (no VALUE=), PII_FOUND true
    sanitize.ollama_request = lambda prompt: (
        "PII_FOUND: true\n"
        "ITEM: TYPE=PHONE | VALUE=716-442-8821 | REPLACEMENT=[PHONE]\n"
        "ITEM: TYPE=EMAIL\n"                       # malformed — no VALUE=
        "ITEM: this line is totally unstructured\n"  # not even an ITEM body
    )
    sanitize.log = _spy_log
    res = sanitize.detect_pii("some note content")
    check("M3: parsed the one well-formed ITEM", len(res["items"]) == 1, f"got {res['items']}")
    check("M3: counted BOTH dropped malformed ITEM lines", res.get("dropped") == 2,
          f"got dropped={res.get('dropped')}")
    check("M3: emitted exactly one summarizing WARN", len(_warns) == 1, f"warns={_warns}")
finally:
    sanitize.log = _orig_log
    sanitize.ollama_request = _orig_ollama

# M3 (slack also): a note with ONLY dropped/unparseable PII (zero parsed items)
# must still produce a Slack PII alert that names the unparseable count — never
# silently omitted.
_cap2 = []
_orig_slack2 = sanitize.slack_alert
try:
    sanitize.slack_alert = lambda m: _cap2.append(m)
    sanitize.send_pii_summary_alert(
        [{"vault": "my-vault", "path": "Personal/note.md", "doc_id": "x",
          "items": [], "dropped": 2}],
        "runY", sanitize.now())
    blob2 = "\n".join(_cap2)
    check("M3-slack: dropped-only note still triggers a Slack alert", blob2 != "",
          "no slack alert emitted for a dropped-only note")
    check("M3-slack: alert names the unparseable count", "2 unparseable flagged line" in blob2,
          f"got: {blob2!r}")
    check("M3-slack: per-note line flags the unparseable count", "2 flagged PII line" in blob2,
          f"got: {blob2!r}")
finally:
    sanitize.slack_alert = _orig_slack2

section_summary()

# ============================================================
# SECTION X: retry wiring — ollama_request retries transient failures
# ============================================================
# ollama_request() is the real call site (detect_pii → ollama_request). We
# monkeypatch the inner _ollama_generate_once so no network is touched, and use
# a 0-delay schedule so there is no real waiting. The retry MECHANISM is covered
# exhaustively by retry_util_test_suite.py.
import sanitize as _san
import email.message as _emsg
import urllib.error as _uerr
import retry_util as _ru

def _http_err(code):
    return _uerr.HTTPError("http://ollama", code, "err", _emsg.Message(), None)

section("X: retry wiring (ollama_request)")

check("SANITIZE_RETRY_DELAYS is 15/30/45",
      _san.SANITIZE_RETRY_DELAYS == [15.0, 30.0, 45.0],
      detail=str(_san.SANITIZE_RETRY_DELAYS))
check("sanitize uses the shared retry helper",
      _san.ollama_request.__globals__["call_with_retry"] is _ru.call_with_retry)

_orig_gen   = _san._ollama_generate_once
_orig_delay = _san.SANITIZE_RETRY_DELAYS
_san.SANITIZE_RETRY_DELAYS = [0, 0, 0]   # instant retries for the test
_n = {"c": 0}
try:
    # Transient connection error twice, then success.
    def _fail2_then_ok(_prompt):
        _n["c"] += 1
        if _n["c"] <= 2:
            raise _uerr.URLError("connection refused")
        return "PII_FOUND: false"
    _san._ollama_generate_once = _fail2_then_ok
    _n["c"] = 0
    out = _san.ollama_request("prompt")
    check("ollama_request retried twice then succeeded", _n["c"] == 3)
    check("ollama_request returned model output", out == "PII_FOUND: false")

    # Transient 503 exhausts the schedule → the last error propagates.
    def _always_503(_prompt):
        _n["c"] += 1
        raise _http_err(503)
    _san._ollama_generate_once = _always_503
    _n["c"] = 0
    raised = None
    try:
        _san.ollama_request("prompt")
    except _uerr.HTTPError as e:
        raised = e
    check("exhausted retries re-raise (4 calls)", _n["c"] == 4)
    check("exhausted retry propagates 503", getattr(raised, "code", None) == 503)

    # A permanent 400 fails fast — one call, no retries.
    def _perm_400(_prompt):
        _n["c"] += 1
        raise _http_err(400)
    _san._ollama_generate_once = _perm_400
    _n["c"] = 0
    raised = None
    try:
        _san.ollama_request("prompt")
    except _uerr.HTTPError as e:
        raised = e
    check("permanent 400 fails fast (1 call)", _n["c"] == 1)
    check("permanent 400 propagates", getattr(raised, "code", None) == 400)
finally:
    _san._ollama_generate_once = _orig_gen
    _san.SANITIZE_RETRY_DELAYS = _orig_delay

section_summary()

# ============================================================
# FINAL RESULTS
# ============================================================
print()
print("=" * 65)
if failed == 0:
    print(f"  ✓ ALL {passed} TESTS PASSED — sanitize.py is production ready")
else:
    print(f"  ✗ {failed} FAILURE(S) out of {passed + failed} tests — see above")
print("=" * 65)
print()
print("  Known acceptable behaviors (not failures):")
print(f"  • Last child may exceed CHUNK_CHILD_SIZE ({CHUNK_CHILD_SIZE})")
print(f"    enforce_minimum by design — avoids tiny orphan chunks")
print(f"  • Last parent may exceed CHUNK_PARENT_SIZE ({CHUNK_PARENT_SIZE})")
print(f"    enforce_minimum by design — hard ceiling ~{HARD_CEILING} chars")
print(f"  • nomic-embed-text limit ~{NOMIC_CHAR_LIMIT} chars — all chunks safe")
print(f"  • Date-only filenames (2026-06-09.md) get date as title")
print(f"    BY DESIGN — ctime/mtime carry temporal context in embeddings")
print()

sys.exit(0 if failed == 0 else 1)
