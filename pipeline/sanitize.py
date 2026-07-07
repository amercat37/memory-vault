#!/usr/bin/env python3
"""
Sanitize Pipeline - PII Detection, Redaction, and Parent Chunking
------------------------------------------------------------------
Reads changed notes from VAULT_MY and VAULT_LLM via CouchDB changes feed,
concatenates LiveSync chunks, applies context-based redaction and
phi4-mini-based PII detection, splits redacted content into parent chunks,
and writes parent chunks to CouchDB for embed.py to process.

Parent chunks are stored in PIPELINE_DB with embedded:false flag.
embed.py reads parent chunks and handles child splitting and Qdrant embedding.

Redaction context is loaded from Private Vault:
  VAULT_PRIVATE: Pipeline/redaction_context.md

Pipeline flow per note:
  1. Reassemble LiveSync chunks → full note text
  2. Apply context-based redactions
  3. Run phi4-mini PII detection on FULL NOTE → collect unknown PII findings
  4. Split redacted text into parent chunks
  5. Write parent chunks to PIPELINE_DB with embedded:false
  6. Save per-note sequence checkpoint

End of run:
  7. Send ONE Slack message summarising all PII findings across all notes

LiveSync chunks are NEVER modified. Vault metadata docs are NEVER modified.
Redacted content lives only in parent chunk documents in PIPELINE_DB.

Checkpointing strategy:
  Sequence is checkpointed per-note using the note's own seq from the changes
  feed. On any unrecoverable error (Ollama failure, CouchDB error, missing
  chunks, empty content), the pipeline logs ERROR, sends a Slack alert, and
  exits immediately. Notes processed before the error are already checkpointed
  and will not reprocess. The failed note and all subsequent notes will
  reprocess on the next run.

  This means:
    - No lost notes — failed note always retries
    - No full reprocess — only failed note and remainder retry
    - No skip bug — pipeline exits rather than advancing past a failed note
    - Crash safe — per-note checkpoint survives unclean crashes

Ollama is warmed up with a tiny prompt before the first note is processed
to prevent cold-start timeouts on the first note of each run.

PII detection always scans the full reassembled note — never per-parent —
to ensure consistent detection without boundary artifacts.

Redaction context — single encrypted note, single flat list:

  redaction_context.md (one note, in private-vault):
    ## Entries
    - <base64 AES-256-GCM ciphertext>  # optional comment, e.g. "SSN"
    - <base64 AES-256-GCM ciphertext>  # optional comment, e.g. "home address"

  Headers are cosmetic only — not parsed for category, since every entry
  is treated identically. Comments (after #) are stripped before decrypting
  and are for human readability only.

  At pipeline startup, every entry is decrypted once using the key from
  pipeline/redaction_key.txt. For each decrypted value, several match
  variants are generated and loaded into a set:
    1. Exact form as stored          e.g. "(716) 442-8821"
    2. Special chars → single space   e.g. "716 442 8821"
    3. Special chars → single dash    e.g. "716-442-8821"
    4. Special chars → single dot     e.g. "716.442.8821"
    5. Fully stripped (digits/letters only) e.g. "7164428821"
  Redaction at note-processing time is a plain substring find/replace
  against all three variants — no regex, no per-category logic, no
  hashing overhead.

  The encryption key is NOT stored in .env. It lives in
  pipeline/redaction_key.txt only until the pipeline image is built (then
  it is baked into the image layer and the host copy is deleted), with a
  recovery copy kept in Vaultwarden. tools/encrypt_pii.py and
  tools/decrypt_pii.py read the same key file to add or inspect entries —
  both require the key file to exist on the host temporarily to run.

Fix 1:  get_note_content returns "" for empty children, None only for missing chunks.
Fix 2:  write_redacted_content accepts db parameter instead of hardcoding VAULT_DB.
Fix 3:  zero total_original guard + empty chunk_data guard in proportional split.
Fix 4:  renamed rev variables to note_rev and seq_rev to avoid shadowing.
Fix 6:  per-note Ollama exception handling — pipeline exits on Ollama failure.
Fix 9:  referenced_ids includes LiveSync-deleted notes children to avoid false orphans.
Fix 10: deepcopy when building updated docs to avoid mutating originals.
Fix 11: VAULT_MY, VAULT_LLM, VAULT_PRIVATE, PIPELINE_DB, SANITIZE_MODEL from .env.
Fix 13: pipeline exits on any error — no silent skipping of failed notes.
Fix 14: size field uses UTF-8 byte length to match LiveSync calculation.
Fix 15: only process .md files — skip .base and other non-markdown files.
Fix 16: loop over VAULT_MY and VAULT_LLM — each vault has its own sanitize_seq.
Fix 17: seq doc ID renamed to pipeline:sanitize_seq:{vault} for clarity.
Fix 18: pipeline_start captured at job start, passed to save_last_seq as last_run.
Fix 20: LiveSync chunks never modified — redacted content written to PIPELINE_DB only.
Fix 21: parent chunks written to PIPELINE_DB with embedded:false for embed.py.
Fix 22: parent splitting logic lives in sanitize.py — no chunker.py dependency.
Fix 23: comprehensive console logging with timestamps for monitoring script.
Fix 24: Ollama timeout increased to 600s (10 minutes) for large notes.
Fix 25: sequence saved per-note after each successful note.
        On any error the pipeline exits immediately — failed note retries next run.
Fix 26: single Slack message per run summarising all PII findings across all notes.
        No message sent if no PII found anywhere.
Fix 27: Ollama warmed up with a tiny prompt before first note to prevent cold-start
        timeouts on the first note of each run.
Fix 28: vault metadata docs are NEVER written back to — writing sanitized_at to
        vault metadata caused every note to reappear in the changes feed on every
        run, causing infinite reprocessing. All audit data lives in parent chunks
        in PIPELINE_DB only.
Fix 29: pipeline exits immediately on any unrecoverable error with ERROR log and
        Slack alert. No silent skipping — failed note and remainder retry next run.
        Errors handled: chunks missing, Ollama failure, empty content after split,
        CouchDB connection errors, CouchDB HTTP errors, checkpoint save failures.
Fix 30: CouchDB connection error on _changes feed fetch now caught and handled —
        logs ERROR, sends Slack alert, exits cleanly. Previously raised unhandled
        exception with no Slack notification.
Fix 31: enforce_minimum now checks ALL chunks, not just the last one. Scans every
        chunk and merges any chunk under min_size into its smaller neighbor.
        Overlap prefix is stripped from the right chunk before merging to prevent
        content duplication. Fixes 178-char middle chunks produced by paragraph
        splitting when short dialogue lines fall between two full-sized blocks.
Fix 32: skip_pii frontmatter flag — add skip_pii: true to a note's frontmatter
        to bypass phi4-mini PII detection for that note. Context redaction (Step 2)
        still runs — known PII from redaction_context.md is still masked. Useful
        for notes containing terminal output, code dumps, or other content that
        confuses the model and produces false positives or long scan times.

        Usage in Obsidian:
          ---
          skip_pii: true
          ---
Fix 33: COUCHDB_BASE read from .env — was hardcoded to http://localhost:5984.
Fix 38: Replaced the entire plaintext/hashed two-tier redaction system with a
        single encrypted note + 3-variant substring matching. redaction_context.md
        is now one flat list of AES-256-GCM encrypted entries (base64), decrypted
        once at pipeline startup using pipeline/redaction_key.txt. Each decrypted
        value generates 3 match variants (exact, special-chars-to-space, fully
        stripped) loaded into a set for plain substring find/replace — no regex,
        no per-category logic, no PBKDF2 hashing overhead. redaction_hashes.md,
        REDACTION_HASHES_PATH, REDACTION_SALT, HASH_REDACTION_PATTERNS, and all
        hashed-tier functions removed entirely.
Fix 39: mask_value default visible characters raised from 2 to 4. Redaction-
        applied Slack messages now also show the word immediately before and
        after each redacted value (apply_context_redactions captures this via
        get_context_words before replacing) — gives enough context to verify
        what was caught without putting the full surrounding sentence in Slack.
        The unknown-PII alert (send_pii_summary_alert) intentionally does NOT
        get this context, since that alert already contains raw, unreviewed
        model output and adding more surrounding text would mean putting more
        unredacted content into Slack for something not yet in
        redaction_context.md. Two Slack messages now sent per run instead of
        one: send_redaction_summary_alert (audit trail of what was actually
        removed) and send_pii_summary_alert (unchanged — "you might want to
        add this" warning about PII not yet covered). Both routed through
        slack_alert_chunked, which splits on line boundaries to stay under
        SLACK_MAX_CHARS (well under Slack's real 16KB hard limit and 40,000-
        char silent-truncation threshold) rather than ever truncating content.
Fix 40: apply_context_redactions no longer touches note frontmatter. The
        "---\\n...\\n---\\n" fence is split off before redaction and
        reattached unmodified afterward, since a redaction variant that
        coincidentally matched a structural YAML word (e.g. "true" inside
        "skip_pii: true") would silently corrupt the frontmatter and break
        check_skip_pii's detection, with no error anywhere. New
        split_frontmatter() helper does the splitting.
Fix 41: apply_context_redactions now processes variants longest-first,
        with alphabetical order as a tiebreaker for equal-length variants
        (sorted by (-len(v), v), not arbitrary set order on either axis).
        When one stored value happened to be a substring of another (e.g.
        a full SSN and a separately-stored fragment that coincidentally
        overlapped it), Python's per-process string hash randomization
        meant the masked OUTPUT shape varied between runs depending on
        which variant happened to be redacted first — not a security gap
        (the sensitive content was removed either way), but it made Slack
        logs inconsistent between runs. The first version of this fix
        sorted by length only, which resolved ordering for variants of
        DIFFERENT lengths but left a gap: two equal-length, mutually-
        overlapping variants (e.g. "4567" and "5678", both substrings of
        "1234567890") still tied on length and fell back to the same
        hash-seed-dependent set order — confirmed by running the same
        input across separate process invocations, which a single
        process's loop cannot catch since the hash seed is fixed for
        that process's whole lifetime. The alphabetical secondary key
        guarantees full determinism regardless of length ties.
Fix 42: make_match_variants rewritten to be Unicode-aware. The previous
        ASCII-only [a-zA-Z0-9] regex class stripped or space-replaced
        accented and other non-ASCII letters, mangling values like
        "José García" into useless variants ("Jos Garc a", "JosGarca")
        that would never match the name as actually written anywhere
        else. Now uses str.isalnum() per character, which correctly
        recognizes accented letters as real alphanumeric content while
        producing identical results to before for all-ASCII values.
Fix 43: make_match_variants now strips leading/trailing whitespace from
        the raw decrypted value before generating variants. An
        accidentally-padded value (e.g. a trailing space left over from
        a copy-paste, encrypted as-is) produced an exact-form variant
        like "  123-45-6789  " that never matched the same SSN as
        normally typed in a real note — only the spaced/stripped
        variants still worked, silently losing exact-match coverage,
        usually the most useful of the three. Internal whitespace (not
        at the edges) is untouched.
        Also added a WARN log when a redaction_context.md entry decrypts
        successfully but produces zero usable variants (blocked by the
        alphanumeric-minimum guard) — previously silent, so there was no
        way to spot an encrypted entry that protects nothing.
Fix 44: Systematic defensive-guard sweep across every redaction-related
        function for None/malformed input, none of which are reachable
        via the real pipeline's actual call sites (confirmed by reading
        each one directly) but are fixed for consistency with the
        degrade-gracefully standard used throughout this file, in case
        any of these functions are ever called directly by future code:
          - make_match_variants(None) raised AttributeError — now
            returns an empty set.
          - apply_context_redactions(None, variants) raised TypeError
            inside split_frontmatter — now returns (content, []) for
            either content=None/"" or variants=None/empty.
          - send_redaction_summary_alert / send_pii_summary_alert raised
            KeyError if an item dict was missing "masked" (or "type" for
            the PII alert) — now use .get() with sensible defaults.
Fix 45: load_redaction_context now warns when a line looks like it was
        meant to be an entry but doesn't start with "- " (hyphen, space)
        exactly — e.g. "* value" (asterisk bullet — Obsidian renders
        both "-" and "*" as bullets visually, but only "- " is the
        literal prefix this parser checks for) or "-value" (missing
        space after the dash). Previously these were silently dropped
        with zero indication, the same failure class the heading-typo
        guard already protects against, just on the bullet marker
        instead of the heading text. The detection regex excludes "---"
        frontmatter fence lines specifically (caught during review: the
        first version incorrectly flagged every "---" line in every
        file, since a fence is also "a dash followed by a non-whitespace
        character" — namely another dash).
Fix 46: secret_reader.py _FILE convention — PIPELINE_PASSWORD and SLACK_WEBHOOK
        now loaded via read_secret() which checks for _FILE variant first
        (e.g. PIPELINE_PASSWORD_FILE=/run/secrets/pipeline_password) and
        falls back to plain env var. Allows secrets to be mounted as files
        in Docker rather than passed as environment variables, keeping them
        out of docker inspect output.
Fix 47: COUCHDB_BASE and OLLAMA_BASE defaults changed from localhost to
        Docker service names (memory-vault-couchdb, memory-vault-ollama)
        since all pipeline scripts now run inside the tools container,
        not on the host directly.
Fix 48: SANITIZE_SKIP_LLM flag — set SANITIZE_SKIP_LLM=true in .env to
        bypass phi4-mini PII detection entirely. Context redaction (Step 2)
        still runs — encrypted entries in redaction_context.md are still
        applied. Useful for users without sufficient CPU/GPU to run local
        models who still want to use the pipeline with manual redaction only.
        Per-note skip_pii frontmatter flag still works independently.
Fix 49: Config now loaded directly from os.environ (12-factor app style) —
        no .env file reading at runtime. Inside the container, env_file in
        docker-compose populates os.environ before startup. On the host,
        export vars manually or use dotenv run. Secrets still come from
        secret_reader.py (_FILE convention).
Fix 50: Parent chunking redesigned for BYTE-PERFECT get_note reassembly.
        The old recursive_split applied overlap at every recursion level (so a
        nested split duplicated the overlap twice) and enforce_minimum injected
        a "\n\n" separator on every merge — both left duplicated/altered bytes
        that get_note's plain concatenation returned. Replaced with a three-stage
        pipeline: split_raw (contiguous, lossless partition recording each
        boundary separator) → apply_overlap (prepend overlap ONCE, recording the
        exact overlap_prefix_len per parent) → enforce_minimum (merge tiny
        parents, inheriting the left-most overlap length, stripping the right
        piece's tracked overlap, injecting NO separator). Each parent_chunk now
        stores overlap_prefix_len; get_note strips exactly that (behind an
        exactness gate) so concatenating parents reproduces the note byte-for-
        byte. Verified by a round-trip property fuzz in the test suites. NOTE:
        this changes stored parent content, so notes must be re-sanitized +
        re-embedded to benefit; the get_note exactness gate keeps pre-existing
        (un-reprocessed) parents safe in the meantime.
"""

import os
import sys
import json
import uuid
import urllib.request
import urllib.error
import urllib.parse
import base64
import datetime
import re

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    print("ERROR: the 'cryptography' package is not installed.", file=sys.stderr)
    print("Install with: pip install cryptography", file=sys.stderr)
    sys.exit(1)

from secret_reader import read_secret
# Shared recursive splitter (parent + child chunking use the identical logic).
# Re-exported here so callers/tests can keep importing these from sanitize.
from text_split import (
    SEPARATORS,
    split_raw,
    apply_overlap,
    enforce_minimum,
    split_text_with_overlap,
    reconstruct as reconstruct_from_parents,
)
# Shared transient-error retry — wraps the phi4-mini/Ollama call so a brief
# Ollama restart/model-reload no longer stops the whole sanitize run.
from retry_util import call_with_retry, parse_delays

# ---------------------------------------------------------------------------
# Config — from environment (12-factor). Inside the container, docker-compose
# env_file populates os.environ before startup. Secrets come from
# secret_reader.py which checks _FILE variants first.
# ---------------------------------------------------------------------------
COUCHDB_BASE        = os.environ.get("COUCHDB_BASE", "http://memory-vault-couchdb:5984")
OLLAMA_BASE         = os.environ.get("OLLAMA_BASE", "http://memory-vault-ollama:11434")
VAULT_MY            = os.environ["VAULT_MY"]
VAULT_LLM           = os.environ["VAULT_LLM"]
PRIVATE_VAULT_DB    = os.environ["VAULT_PRIVATE"]
PIPELINE_DB         = os.environ["PIPELINE_DB"]
SANITIZE_MODEL      = os.environ.get("SANITIZE_MODEL", "phi4-mini")
SANITIZE_SKIP_LLM   = os.environ.get("SANITIZE_SKIP_LLM", "false").lower() == "true"
REDACTION_CTX_PATH  = os.environ.get("REDACTION_CTX_PATH", "Pipeline/redaction_context.md")
SLACK_WEBHOOK       = read_secret("SLACK_WEBHOOK", default="")

PIPELINE_USER       = os.environ["PIPELINE_USER"]
PIPELINE_PASSWORD   = read_secret("PIPELINE_PASSWORD")

# Vaults to sanitize — VAULT_PRIVATE excluded (never touched by pipeline)
VAULTS = [VAULT_MY, VAULT_LLM]

# Parent chunk config — all in characters
CHUNK_PARENT_SIZE     = int(os.environ.get("CHUNK_PARENT_SIZE",     4000))
CHUNK_PARENT_OVERLAP  = int(os.environ.get("CHUNK_PARENT_OVERLAP",   600))
CHUNK_PARENT_MIN_SIZE = int(os.environ.get("CHUNK_PARENT_MIN_SIZE", 2000))

# Startup validation — catch misconfigured chunk settings before any work is done
if CHUNK_PARENT_OVERLAP >= CHUNK_PARENT_SIZE:
    print(
        f"ERROR: CHUNK_PARENT_OVERLAP ({CHUNK_PARENT_OVERLAP}) must be less than "
        f"CHUNK_PARENT_SIZE ({CHUNK_PARENT_SIZE}). "
        f"Check your .env configuration.",
        file=sys.stderr
    )
    sys.exit(1)
if CHUNK_PARENT_MIN_SIZE >= CHUNK_PARENT_SIZE:
    print(
        f"ERROR: CHUNK_PARENT_MIN_SIZE ({CHUNK_PARENT_MIN_SIZE}) must be less than "
        f"CHUNK_PARENT_SIZE ({CHUNK_PARENT_SIZE}). "
        f"Check your .env configuration.",
        file=sys.stderr
    )
    sys.exit(1)

# Ollama timeout — 10 minutes for large notes
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT", 600))

# phi4-mini generation options — passed on every /api/generate call.
#   num_ctx     — context window (prompt + output) in TOKENS. Ollama's runtime
#                 default (~2k-4k) is far below phi4-mini's 131072 capacity, so
#                 large notes were silently truncated and PII in the dropped tail
#                 was never scanned. 32768 (~95-125k chars) covers multi-hour
#                 meeting transcripts. Notes larger than this still have their
#                 tail truncated and left unscanned (accepted tradeoff — README).
#   num_predict — max OUTPUT tokens. Default -1 (unbounded) let a repetition loop
#                 run until OLLAMA_TIMEOUT (the 600s hang). 1024 bounds a runaway to
#                 1024 tokens (~2 min on this CPU-only host at ~9 tok/s) instead of
#                 the full 600s; real PII output (a PII_FOUND line + a few ITEM
#                 lines) is far smaller, so legitimate findings are never clipped.
#   temperature — 0 = greedy/deterministic decoding. PII detection is an
#                 extraction task (find the spans), not creative generation, so
#                 sampling adds only run-to-run variance. 0 makes redaction
#                 reproducible — same note → same result — which is what a privacy
#                 tool wants, and lets the model_tests benchmark be a real gate.
OLLAMA_NUM_CTX     = int(os.environ.get("OLLAMA_NUM_CTX",     32768))
OLLAMA_NUM_PREDICT = int(os.environ.get("OLLAMA_NUM_PREDICT", 1024))
OLLAMA_TEMPERATURE = float(os.environ.get("OLLAMA_TEMPERATURE", 0))

# Retry backoff for the phi4-mini/Ollama call. 3 retries (4 total attempts)
# across up to 90s: 15 → 30 → 45s. Ollama is owned, so its transient failures
# (container restart, model reload) heal in seconds; this schedule rides those
# out while a genuinely-down Ollama still surfaces quickly (a permanent 4xx is
# never retried). Comma-separated seconds, env-overridable; malformed → default.
SANITIZE_RETRY_DELAYS = parse_delays(os.environ.get("SANITIZE_RETRY_DELAYS"),
                                     [15, 30, 45])

OLLAMA_OPTIONS     = {"num_ctx": OLLAMA_NUM_CTX, "num_predict": OLLAMA_NUM_PREDICT,
                      "temperature": OLLAMA_TEMPERATURE}

# Truncation heads-up: Ollama silently drops the tail of any note whose prompt
# exceeds num_ctx, leaving it unscanned for unknown PII. We flag that from the
# note's char length (Ollama's own prompt_eval_count is unreliable for this).
# Chars-per-token is intentionally LOW (~3) so we flag possible truncation rather
# than miss it — real ratio is ~3-4. Budget = usable input window in chars.
OLLAMA_CHARS_PER_TOKEN  = int(os.environ.get("OLLAMA_CHARS_PER_TOKEN", 3))
PII_SCAN_CHAR_BUDGET    = (OLLAMA_NUM_CTX - OLLAMA_NUM_PREDICT) * OLLAMA_CHARS_PER_TOKEN

# Warmup timeout — shorter than OLLAMA_TIMEOUT; phi4-mini cold-loads in ~30s
# on CPU-only hardware. 90s gives enough runway without hanging forever.
OLLAMA_WARMUP_TIMEOUT = int(os.environ.get("OLLAMA_WARMUP_TIMEOUT", 90))
# Timeout for CouchDB and Qdrant HTTP calls — 30s is generous for local services
COUCH_QDRANT_TIMEOUT = int(os.environ.get("COUCH_QDRANT_TIMEOUT", 30))

# SEPARATORS is imported from text_split (shared parent+child splitter).

# Encryption key path — NOT in .env. Only present on the host before the
# pipeline image is built (then baked into the image, host copy deleted).
REDACTION_KEY_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "redaction_key.txt"
)
NONCE_SIZE = 12  # bytes — must match tools/encrypt_pii.py and tools/decrypt_pii.py

# ---------------------------------------------------------------------------
# Run ID — unique per pipeline execution for log correlation
# ---------------------------------------------------------------------------
RUN_ID = str(uuid.uuid4())[:8]

# ---------------------------------------------------------------------------
# Logging — timestamped console output
# ---------------------------------------------------------------------------
def log(level, msg, indent=0):
    ts     = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    prefix = {
        "INFO":  "    ",
        "OK":    "  ✓ ",
        "WARN":  "  ⚠ ",
        "ERROR": "  ✗ ",
        "SKIP":  "  - ",
        "DATA":  "    ",
        "HEAD":  "",
    }.get(level, "    ")
    pad = " " * indent
    print(f"{ts}  [{RUN_ID}] {pad}{prefix}{msg}", flush=True)

def log_separator(char="─", width=54):
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"{ts}  [{RUN_ID}]  {char * width}", flush=True)

# ---------------------------------------------------------------------------
# Timing helpers
# ---------------------------------------------------------------------------
def now():
    return datetime.datetime.now(datetime.timezone.utc)

def now_ms():
    return int(now().timestamp() * 1000)

def format_duration(seconds):
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m {seconds % 60:.1f}s"

# ---------------------------------------------------------------------------
# Masking helper
# ---------------------------------------------------------------------------
def mask_value(value, visible=2):
    # visible=2 (lowered from 4): the redaction summary no longer shows masked
    # chars at all (length-only, see send_redaction_summary_alert), and the PII
    # summary keeps a short 2-char prefix purely so you can recognize what the
    # model flagged. Fewer leaked chars into Slack AND into the redacted content
    # this mask replaces inline.
    if not value:
        return "***"
    if len(value) <= visible:
        return value[0] + "***"
    return f"{value[:visible]}***"

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
credentials   = base64.b64encode(f"{PIPELINE_USER}:{PIPELINE_PASSWORD}".encode()).decode()
couch_headers = {
    "Authorization": f"Basic {credentials}",
    "Content-Type":  "application/json"
}

def encode_doc_id(doc_id):
    return urllib.parse.quote(doc_id, safe="")

def couch_request(method, url, data=None):
    body = json.dumps(data).encode() if data else None
    req  = urllib.request.Request(url, data=body, headers=couch_headers, method=method)
    with urllib.request.urlopen(req, timeout=COUCH_QDRANT_TIMEOUT) as resp:
        return json.loads(resp.read())

def _log_ollama_retry(attempt, total, wait, exc):
    # Called by call_with_retry before each backoff sleep so a transient Ollama
    # failure and its retry are visible in the sanitize log.
    log("WARN",
        f"{SANITIZE_MODEL} call failed (attempt {attempt}/{total}): {exc} — "
        f"retrying in {wait:.0f}s...")

def _ollama_generate_once(prompt):
    data = {"model": SANITIZE_MODEL, "prompt": prompt, "stream": False,
            "options": OLLAMA_OPTIONS}
    body = json.dumps(data).encode()
    req  = urllib.request.Request(
        f"{OLLAMA_BASE}/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT) as resp:
        return json.loads(resp.read())["response"]

def ollama_request(prompt):
    # Retry transient Ollama failures (5xx/connection blip/timeout) per
    # SANITIZE_RETRY_DELAYS. On exhaustion the last exception re-raises so
    # detect_pii's caller alerts + stops the run exactly as before.
    return call_with_retry(
        lambda: _ollama_generate_once(prompt),
        SANITIZE_RETRY_DELAYS,
        on_retry=_log_ollama_retry,
    )

def slack_alert(message):
    if not SLACK_WEBHOOK:
        log("WARN", "Slack webhook not configured — alert not sent.")
        log("DATA", message)
        return
    data = {"text": message}
    body = json.dumps(data).encode()
    req  = urllib.request.Request(
        SLACK_WEBHOOK,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10):
            log("OK", "Slack alert sent.")
    except Exception as e:
        log("ERROR", f"Slack alert failed: {e}")

SLACK_MAX_CHARS = 3000

def slack_alert_chunked(lines, header_lines=None):
    if not lines:
        return

    header_lines = header_lines or []

    worst_case_prefix = header_lines + ["_(message 99 of 99)_", ""]
    prefix_reserve = sum(len(l) + 1 for l in worst_case_prefix)
    effective_max = max(SLACK_MAX_CHARS - prefix_reserve, 500)

    chunks = []
    current = []
    current_len = 0

    for line in lines:
        line_len = len(line) + 1
        if current and current_len + line_len > effective_max:
            chunks.append(current)
            current = []
            current_len = 0
        current.append(line)
        current_len += line_len

    if current:
        chunks.append(current)

    total = len(chunks)
    for i, chunk in enumerate(chunks, 1):
        if total > 1:
            prefix = header_lines + [f"_(message {i} of {total})_", ""]
        else:
            prefix = []
        message = "\n".join(prefix + chunk)
        slack_alert(message)

def send_pii_summary_alert(pii_findings, run_id, pipeline_start):
    if not pii_findings:
        log("INFO", "No PII findings this run — no Slack alert needed.")
        return

    total_notes = len(pii_findings)
    total_items = sum(len(f["items"]) for f in pii_findings)
    # M3: dropped = ITEM lines the model flagged but we couldn't parse. Surface
    # them in the Slack alert too (not just the local WARN log) so a
    # malformed-but-real detection is never silently checkpointed as clean.
    total_dropped = sum(f.get("dropped", 0) for f in pii_findings)

    summary_line = f"{total_notes} note(s) with {total_items} unknown PII item(s) detected"
    if total_dropped:
        summary_line += f" + {total_dropped} unparseable flagged line(s)"
    summary_line += ":"

    header = [
        f"⚠ *Sanitize Pipeline — PII Alert*   run: `{run_id}`",
        f"Started: {pipeline_start.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        summary_line,
        "─" * 48,
    ]

    body = []
    for finding in pii_findings:
        body.append(f"*{finding['path']}*  (vault: {finding['vault']})")
        for item in finding["items"]:
            body.append(f"  • [{item.get('type', 'UNKNOWN')}] `{item.get('masked', '***')}`")
        dropped = finding.get("dropped", 0)
        if dropped:
            body.append(f"  • ⚠ {dropped} flagged PII line(s) could not be parsed — "
                        f"check the raw model output for this note")
        body.append("")

    body.append("Add to `redaction_context.md` in Private Vault if needed.")

    log("INFO", f"Sending PII summary Slack alert ({total_notes} notes, {total_items} items)...")
    slack_alert_chunked(header + body, header_lines=header[:2])

def send_redaction_summary_alert(redaction_findings, run_id, pipeline_start):
    if not redaction_findings:
        log("INFO", "No redactions applied this run — no Slack alert needed.")
        return

    total_notes = len(redaction_findings)
    total_items = sum(len(f["items"]) for f in redaction_findings)

    header = [
        f"🔒 *Sanitize Pipeline — Redactions Applied*   run: `{run_id}`",
        f"Started: {pipeline_start.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"{total_notes} note(s) with {total_items} redaction(s) applied:",
        "─" * 48,
    ]

    body = []
    for finding in redaction_findings:
        body.append(f"*{finding['path']}*  (vault: {finding['vault']})")
        for item in finding["items"]:
            # M1/M2: never post the adjacent context words (word_before/after) —
            # a neighbor can itself be another secret. And don't post a char
            # prefix of the value. Report length + occurrence count only: enough
            # to know a redaction happened and roughly what, zero content leak.
            length = item.get("length", 0)
            count  = item.get("count", 1)
            times  = f" ×{count}" if count and count > 1 else ""
            body.append(f"  • redacted a {length}-char value{times}")
        body.append("")

    log("INFO",
        f"Sending redaction summary Slack alert ({total_notes} notes, {total_items} items)...")
    slack_alert_chunked(header + body, header_lines=header[:2])

def send_error_alert(reason, vault, path, run_id, pipeline_start):
    lines = [
        f"✗ *Sanitize Pipeline — Early Exit*   run: `{run_id}`",
        f"Started: {pipeline_start.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"Vault:   {vault}",
        f"Note:    {path}",
        f"Reason:  {reason}",
        f"",
        f"Notes processed before this error are checkpointed and safe.",
        f"This note and all remaining notes will reprocess tomorrow.",
        f"Check logs for full details.",
    ]
    log("INFO", "Sending early-exit Slack alert...")
    slack_alert("\n".join(lines))

# ---------------------------------------------------------------------------
# Ollama warmup — prevents cold-start timeout on first note
# ---------------------------------------------------------------------------
def warmup_ollama():
    try:
        log("INFO", f"Warming up {SANITIZE_MODEL} (timeout: {OLLAMA_WARMUP_TIMEOUT}s)...")
        warmup_start = now()
        data = {"model": SANITIZE_MODEL, "prompt": "Say OK.", "stream": False,
                "options": OLLAMA_OPTIONS}
        body = json.dumps(data).encode()
        req  = urllib.request.Request(
            f"{OLLAMA_BASE}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=OLLAMA_WARMUP_TIMEOUT) as resp:
            json.loads(resp.read())
        warmup_duration = (now() - warmup_start).total_seconds()
        log("OK", f"{SANITIZE_MODEL} warmed up and ready.  ({format_duration(warmup_duration)})")
        return True
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        log("WARN", f"Warmup failed — {SANITIZE_MODEL} may be unavailable: {e}")
        return False

# ---------------------------------------------------------------------------
# CouchDB sequence helpers — per-note checkpointing
# ---------------------------------------------------------------------------
def sanitize_seq_doc_id(vault):
    return f"pipeline:sanitize_seq:{vault}"

def get_last_seq(vault):
    doc_id = sanitize_seq_doc_id(vault)
    try:
        doc = couch_request("GET", f"{COUCHDB_BASE}/{PIPELINE_DB}/{encode_doc_id(doc_id)}")
        return doc.get("last_seq", "0"), doc.get("_rev")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "0", None
        raise

def save_seq_checkpoint(vault, seq, pipeline_start, rev=None):
    doc_id = sanitize_seq_doc_id(vault)
    doc    = {
        "_id":      doc_id,
        "last_seq": seq,
        "last_run": pipeline_start.isoformat(),
        "run_id":   RUN_ID
    }
    if rev:
        doc["_rev"] = rev
    result = couch_request("PUT", f"{COUCHDB_BASE}/{PIPELINE_DB}/{encode_doc_id(doc_id)}", doc)
    return result.get("rev")

# ---------------------------------------------------------------------------
# CouchDB chunk helpers
# ---------------------------------------------------------------------------
def get_chunks(doc, db):
    children = doc.get("children", [])
    if not children:
        return []

    log("DATA", f"Fetching {len(children)} LiveSync chunk(s)...")
    # Single bulk fetch instead of N+1 sequential GETs.
    try:
        result = couch_request(
            "POST",
            f"{COUCHDB_BASE}/{db}/_all_docs?include_docs=true",
            {"keys": children},
        )
    except urllib.error.HTTPError as e:
        log("ERROR", f"bulk chunk fetch HTTP {e.code}: {e.reason}")
        raise

    by_id = {}
    for row in result.get("rows", []):
        d = row.get("doc")
        if d is not None and not row.get("error"):
            by_id[row.get("key")] = d

    chunks  = []
    missing = []
    for chunk_id in children:  # preserve children order
        d = by_id.get(chunk_id)
        if d is None:
            missing.append(chunk_id)
            log("ERROR", f"{chunk_id}  NOT FOUND — not yet synced to CouchDB", indent=2)
        else:
            chunks.append(d)
            log("OK", f"{chunk_id}  ({len(d.get('data', ''))} chars)", indent=2)

    if missing:
        log("ERROR", f"{len(missing)} chunk(s) missing — note not fully synced.")
        return None

    return chunks

def get_note_content(doc, db):
    children = doc.get("children", [])
    if not children:
        return ""
    chunks = get_chunks(doc, db=db)
    if chunks is None:
        return None
    if not chunks:
        return ""
    return "".join(chunk.get("data", "") for chunk in chunks)

# ---------------------------------------------------------------------------
# Title extraction
# ---------------------------------------------------------------------------
def extract_title(content, doc_id):
    fm_match = re.match(r'^---\s*\n(.*?)\n---\s*\n', content, re.DOTALL)
    if fm_match:
        for line in fm_match.group(1).splitlines():
            if line.strip().lower().startswith("title:"):
                title = line.split(":", 1)[1].strip().strip('"').strip("'")
                if title:
                    return title

    filename = doc_id.split("/")[-1]
    filename = re.sub(r'\.md$', '', filename, flags=re.IGNORECASE)
    filename = re.sub(r'^\d{4}-\d{2}-\d{2}[-_]?', '', filename)
    title    = filename.replace("-", " ").replace("_", " ").strip()
    return title.title() if title else doc_id.split("/")[-1].replace(".md", "")

# ---------------------------------------------------------------------------
# skip_pii frontmatter flag
# ---------------------------------------------------------------------------
def check_skip_pii(content):
    fm_match = re.match(r'^---\s*\n(.*?)\n---\s*\n', content, re.DOTALL)
    if fm_match:
        for line in fm_match.group(1).splitlines():
            if re.match(r'^\s*skip_pii\s*:\s*true\s*(#.*)?$', line, re.IGNORECASE):
                return True
    return False

def parse_frontmatter_list(content, key):
    """Extract an optional frontmatter field as a list of trimmed strings.
    Supports the three YAML forms authors actually use (no PyYAML in this env):

        key: alpha, beta            # comma-separated scalar
        key: [alpha, beta]          # inline flow list
        key:                        # block list
          - alpha
          - beta

    Returns [] when the field is absent or empty. Key match is case-insensitive;
    surrounding quotes are stripped from each value. Used for `topics`/`attendees`
    (embed.py prepends them to each child's embedding header)."""
    fm_match = re.match(r'^---\s*\n(.*?)\n---\s*\n', content, re.DOTALL)
    if not fm_match:
        return []

    def _clean(items):
        return [v.strip().strip('"\'').strip() for v in items if v.strip().strip('"\'').strip()]

    lines = fm_match.group(1).splitlines()
    for i, line in enumerate(lines):
        m = re.match(r'^\s*' + re.escape(key) + r'\s*:\s*(.*)$', line, re.IGNORECASE)
        if not m:
            continue
        value = m.group(1).strip()
        if value.startswith('['):                                # inline flow list
            end = value.find(']')                                # tolerate trailing text after ]
            if end != -1:
                return _clean(value[1:end].split(','))
            # unclosed '[' (malformed) — fall through and treat as scalar text
        if value:                                                # scalar / comma list
            # NOTE: '#' is intentionally NOT treated as a YAML comment here —
            # ticket refs like "#AI-13948" are legitimate values in these notes.
            return _clean(value.split(','))
        # empty value → block list on the following "- item" lines
        items = []
        for nxt in lines[i + 1:]:
            bm = re.match(r'^\s*-\s+(.*)$', nxt)
            if not bm:
                break                                            # end of the block list
            items.append(bm.group(1))
        return _clean(items)
    return []

# ---------------------------------------------------------------------------
# Date formatting
# ---------------------------------------------------------------------------
def format_date(ms_timestamp):
    # Full RFC 3339 (date + time + Z), not date-only. The original
    # "%Y-%m-%d" permanently discarded the time-of-day from CouchDB's
    # millisecond timestamps. embed.py's to_qdrant_datetime accepts both
    # this and the legacy date-only form, so already-stored parent_chunk
    # docs keep working.
    if not ms_timestamp:
        return "unknown"
    try:
        return datetime.datetime.fromtimestamp(
            int(ms_timestamp) / 1000,
            tz=datetime.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OSError, OverflowError):
        return "unknown"

# ---------------------------------------------------------------------------
# Parent chunking — thin wrappers over the shared splitter (text_split.py).
# split_raw / apply_overlap / enforce_minimum / reconstruct_from_parents are
# imported at the top of this module; the wrappers below just bind the
# CHUNK_PARENT_* sizes. Each parent stores its overlap_prefix_len so get_note
# can strip it and reassemble the note byte-for-byte.
# ---------------------------------------------------------------------------
def split_into_parents_with_overlap(redacted_text):
    """Full parent pipeline -> list of (content, overlap_prefix_len), in order.
    A note that is empty or entirely whitespace yields ZERO parents (nothing to
    embed - matching LiveSync and embed.py). Whitespace INSIDE a content note is
    never dropped (see text_split.split_raw)."""
    return split_text_with_overlap(
        redacted_text, CHUNK_PARENT_SIZE, CHUNK_PARENT_OVERLAP, CHUNK_PARENT_MIN_SIZE)


def split_into_parents(redacted_text):
    """Content-only view of split_into_parents_with_overlap - just the parent
    text strings, in order. The write path uses split_into_parents_with_overlap
    directly to get each parent's overlap_prefix_len for storage."""
    return [content for content, _ in split_into_parents_with_overlap(redacted_text)]

# ---------------------------------------------------------------------------
# Parent chunk document helpers
# ---------------------------------------------------------------------------
def make_parent_doc_id(doc_id, parent_index):
    return f"p:{doc_id}:parent:{parent_index}"

def delete_existing_parents(doc_id):
    # Find ALL existing parents for this doc_id via a single indexed _find,
    # then delete them. A probe-by-index loop (0,1,2,...) stops at the first
    # gap, so a prior crashed run leaving a non-contiguous index (e.g. parents
    # 0 and 2 but not 1) would leave parent 2 stale and still searchable.
    query = {
        "selector": {"type": "parent_chunk", "doc_id": doc_id},
        "fields":   ["_id", "_rev"],
        "limit":    10000,
    }
    try:
        result  = couch_request("POST", f"{COUCHDB_BASE}/{PIPELINE_DB}/_find", query)
        parents = result.get("docs", [])
    except urllib.error.HTTPError as e:
        log("ERROR", f"delete_existing_parents _find failed for {doc_id}: HTTP {e.code}")
        raise

    deleted = 0
    for p in parents:
        couch_request(
            "DELETE",
            f"{COUCHDB_BASE}/{PIPELINE_DB}/{encode_doc_id(p['_id'])}?rev={p['_rev']}"
        )
        log("SKIP", f"Deleted stale parent: {p['_id']}", indent=2)
        deleted += 1
    if deleted:
        log("DATA", f"Deleted {deleted} stale parent chunk(s).", indent=2)

def write_parents_to_couchdb(doc_id, vault, path, parents, ctime_ms, mtime_ms,
                              title, pipeline_start, attendees=None, topics=None):
    ctime      = format_date(ctime_ms)
    mtime      = format_date(mtime_ms)
    attendees  = attendees or []
    topics     = topics or []
    parent_ids = []

    delete_existing_parents(doc_id)

    total_chars_out = 0

    # `parents` is a list of (content, overlap_prefix_len) pairs from
    # split_into_parents_with_overlap. overlap_prefix_len is the exact number of
    # leading chars each parent duplicates from the previous parent's tail
    # (0 for parent 0); get_note strips it to reassemble the note byte-perfectly.
    for i, (parent_content, overlap_prefix_len) in enumerate(parents):
        parent_doc_id = make_parent_doc_id(doc_id, i)
        parent_doc    = {
            "_id":                parent_doc_id,
            "type":               "parent_chunk",
            "doc_id":             doc_id,
            "path":               path,
            "vault":              vault,
            "parent_index":       i,
            "total_parents":      len(parents),
            "content":            parent_content,
            "content_chars":      len(parent_content),
            "overlap_prefix_len": overlap_prefix_len,
            "attendees":          attendees,
            "topics":             topics,
            "title":              title,
            "ctime":              ctime,
            "mtime":              mtime,
            "sanitized_at":       pipeline_start.isoformat(),
            "run_id":             RUN_ID,
            "embedded":           False
        }
        couch_request(
            "PUT",
            f"{COUCHDB_BASE}/{PIPELINE_DB}/{encode_doc_id(parent_doc_id)}",
            parent_doc
        )
        total_chars_out += len(parent_content)
        parent_ids.append(parent_doc_id)
        log("OK",
            f"Parent {i}/{len(parents)-1}  "
            f"{len(parent_content)} chars  "
            f"embedded:false  "
            f"vault:{vault}  "
            f"→ {parent_doc_id}",
            indent=2)

    log("DATA",
        f"Parents written: {len(parent_ids)}  "
        f"total chars out: {total_chars_out}  "
        f"db: {PIPELINE_DB}",
        indent=2)

    return parent_ids, total_chars_out

# ---------------------------------------------------------------------------
# Encryption key — loaded once at startup
# ---------------------------------------------------------------------------
def load_redaction_key():
    if not os.path.exists(REDACTION_KEY_PATH):
        log("WARN", f"{REDACTION_KEY_PATH} not found — redaction will be disabled.")
        return None

    with open(REDACTION_KEY_PATH) as f:
        key_hex = f.read().strip()

    if not key_hex:
        log("WARN", "redaction_key.txt is empty — redaction will be disabled.")
        return None

    try:
        key_bytes = bytes.fromhex(key_hex)
    except ValueError:
        log("ERROR", "redaction_key.txt does not contain valid hex — redaction will be disabled.")
        return None

    if len(key_bytes) != 32:
        log("ERROR",
            f"redaction_key.txt must be 32 bytes (64 hex chars) for AES-256 — "
            f"got {len(key_bytes)} bytes. Redaction will be disabled.")
        return None

    return key_bytes

def decrypt_entry(encrypted_b64, key_bytes):
    try:
        blob = base64.b64decode(encrypted_b64)
        nonce = blob[:NONCE_SIZE]
        ciphertext = blob[NONCE_SIZE:]
        aesgcm = AESGCM(key_bytes)
        return aesgcm.decrypt(nonce, ciphertext, None).decode()
    except Exception:
        return None

# ---------------------------------------------------------------------------
# Match-variant generation
# ---------------------------------------------------------------------------
def _join_runs(value, sep):
    # Collapse every run of non-alphanumeric characters down to a single `sep`,
    # trimming any leading/trailing separator. sep="" produces the fully
    # stripped (alphanumeric-only) form. So "(716) 442-8821" becomes:
    #   sep=" " -> "716 442 8821"   sep="-" -> "716-442-8821"
    #   sep="." -> "716.442.8821"   sep=""  -> "7164428821"
    out = []
    prev_special = False
    for c in value:
        if c.isalnum():
            out.append(c)
            prev_special = False
        else:
            if sep and not prev_special:
                out.append(sep)
            prev_special = True
    joined = "".join(out)
    return joined.strip(sep) if sep else joined


def make_match_variants(value):
    if value is None:
        return set()

    value = value.strip()
    alnum_count = sum(1 for c in value if c.isalnum())
    if alnum_count < 2:
        return set()

    # Exact form as stored, plus one variant per common separator style so a
    # value written with different punctuation in a note still matches. Phone
    # numbers especially appear as "716 442 8821", "716-442-8821",
    # "716.442.8821", or "7164428821"; redaction substring-matches the note
    # text, so each format needs its own variant (the note itself is never
    # normalized). sep="" is the fully-stripped form.
    variants = {value}
    for sep in (" ", "-", ".", ""):
        v = _join_runs(value, sep)
        if v:
            variants.add(v)

    return variants

# ---------------------------------------------------------------------------
# Redaction context — loaded from private-vault, decrypted, expanded
# ---------------------------------------------------------------------------
def load_redaction_context():
    variants = set()

    key_bytes = load_redaction_key()
    if key_bytes is None:
        return variants

    try:
        log("INFO", f"Searching {PRIVATE_VAULT_DB} for: {REDACTION_CTX_PATH}")
        result = couch_request(
            "POST",
            f"{COUCHDB_BASE}/{PRIVATE_VAULT_DB}/_find",
            {
                "selector": {
                    "path":     REDACTION_CTX_PATH,
                    "deleted":  {"$exists": False},
                    "_deleted": {"$exists": False}
                },
                "limit": 1
            }
        )
        docs = result.get("docs", [])
        doc = docs[0] if docs else None

        if not doc:
            log("WARN", f"{REDACTION_CTX_PATH} not found — using empty context.")
            return variants

        log("OK", f"Found redaction_context.md  doc_id:{doc['_id']}")
        content = get_note_content(doc, db=PRIVATE_VAULT_DB)

        if content is None:
            log("WARN", "redaction_context.md chunks missing — using empty context.")
            return variants
        if not content:
            log("WARN", "redaction_context.md is empty — using empty context.")
            return variants

        entries_loaded  = 0
        entries_failed  = 0

        for line in content.splitlines():
            line = line.strip()
            if not line.startswith("- "):
                if line.startswith("* ") or re.match(r'^-(?!-)\S', line):
                    log("WARN",
                        "A line in redaction_context.md looks like it was "
                        "meant to be an entry but doesn't start with "
                        "'- ' (hyphen, space) exactly — it will be "
                        "silently skipped. Check for a wrong bullet "
                        "marker (e.g. '*' instead of '-') or a missing "
                        "space after the dash.")
                continue

            entry = line[2:].strip()
            if "#" in entry:
                entry = entry.split("#")[0].strip()
            if not entry:
                continue

            decrypted = decrypt_entry(entry, key_bytes)
            if decrypted is None:
                entries_failed += 1
                log("WARN",
                    "An entry in redaction_context.md failed to decrypt "
                    "(wrong key, or corrupted) — skipped.")
                continue

            new_variants = make_match_variants(decrypted)
            if not new_variants:
                log("WARN",
                    "An entry in redaction_context.md decrypted "
                    "successfully but produced no usable match variants "
                    "(fewer than 2 alphanumeric characters) — this entry "
                    "is not protecting anything. Consider removing it.")
            variants |= new_variants
            entries_loaded += 1

        if entries_failed > 0:
            msg = (
                f"FATAL: {entries_failed} redaction-context "
                f"entr{'y' if entries_failed == 1 else 'ies'} failed to decrypt "
                f"(wrong or rotated redaction key?). Aborting before sanitization — "
                f"continuing would embed known PII unredacted into Qdrant."
            )
            log("ERROR", msg)
            try:
                slack_alert(msg)
            except Exception:
                pass
            sys.exit(1)

        log("OK",
            f"Redaction context loaded  entries: {entries_loaded}  "
            f"match variants: {len(variants)}"
            + (f"  failed: {entries_failed}" if entries_failed else ""))

    except Exception as e:
        log("ERROR", f"Error loading redaction context: {e}")
        import traceback
        traceback.print_exc()

    return variants

def get_context_words(content, value, match_start):
    match_end   = match_start + len(value)
    before_text = content[:match_start]
    after_text  = content[match_end:]

    before_words = before_text.split()
    after_words  = after_text.split()

    word_before = before_words[-1] if before_words else ""
    word_after  = after_words[0] if after_words else ""
    return word_before, word_after

# ---------------------------------------------------------------------------
# Redaction — plain substring find/replace against the variant set
# ---------------------------------------------------------------------------
def split_frontmatter(content):
    fm_match = re.match(r'^---\s*\n.*?\n---\s*\n', content, re.DOTALL)
    if fm_match:
        end = fm_match.end()
        return content[:end], content[end:]
    return "", content

def apply_context_redactions(content, variants):
    if not content or not variants:
        return content, []

    frontmatter, body = split_frontmatter(content)

    redacted       = body
    redacted_items = []

    for value in sorted(variants, key=lambda v: (-len(v), v)):
        if value and value in redacted and "***" not in value:
            match_start         = redacted.find(value)
            word_before, word_after = get_context_words(redacted, value, match_start)
            masked   = mask_value(value)
            # word_before/word_after describe the FIRST occurrence, but replace()
            # masks ALL of them — record how many were masked so the audit no
            # longer under-reports a value that appears more than once. (#15)
            occurrences = redacted.count(value)
            redacted = redacted.replace(value, masked)
            redacted_items.append({
                "category":    "entry",
                "value":       value,
                "masked":      masked,
                "count":       occurrences,
                "word_before": word_before,
                "word_after":  word_after,
            })

    return frontmatter + redacted, redacted_items

# ---------------------------------------------------------------------------
# PII detection via local model — always full note, never per-parent
# ---------------------------------------------------------------------------
PII_PROMPT = """You are a PII detection assistant. Analyze the following note and identify personally identifiable information (PII).

Only flag clear and obvious PII. If you are unsure, do not flag it.

Detect the following types:
- ADDRESS: a physical home or personal address
- PHONE: a phone number
- SSN: Social Security Number
- SIN: Social Insurance Number
- BANK_ACCOUNT: bank or investment account numbers
- PASSWORD: passwords or credentials
- CREDIT_CARD: credit card numbers

Respond using this exact format and nothing else. No markdown, no explanation, no preamble.

If PII is found:
PII_FOUND: true
ITEM: TYPE=<type> | VALUE=<exact value> | REPLACEMENT=[<type>]

If no PII found:
PII_FOUND: false

Note content:
---
{content}
---"""

def detect_pii(content):
    prompt    = PII_PROMPT.format(content=content)
    raw       = ollama_request(prompt)
    items     = []
    pii_found = False
    dropped   = 0   # M3: ITEM: lines the model emitted but we couldn't parse

    for line in raw.strip().splitlines():
        line = line.strip()
        if line.startswith("PII_FOUND:"):
            pii_found = "true" in line.lower()
        elif line.startswith("ITEM:"):
            parts = line[5:].strip().split("|")
            item  = {}
            for part in parts:
                part = part.strip()
                if part.startswith("TYPE="):
                    item["type"] = part[5:].strip()
                elif part.startswith("VALUE="):
                    item["value"] = part[6:].strip()
                elif part.startswith("REPLACEMENT="):
                    item["replacement"] = part[12:].strip()
            if "type" in item and "value" in item:
                items.append(item)
            else:
                # M3: the model flagged something on this line but it didn't
                # parse (missing TYPE=/VALUE=, reformatted, markdown-wrapped).
                # Do NOT silently drop a potential PII hit — count it and WARN,
                # so a malformed-but-real detection is visible for review rather
                # than checkpointed as "clean".
                dropped += 1

    if dropped:
        log("WARN", f"detect_pii: {dropped} flagged ITEM line(s) could not be parsed "
                    f"and were dropped — possible PII not captured. Check the raw model "
                    f"output for this note.")

    return {
        "pii_found": pii_found or len(items) > 0,
        "items":     items,
        "dropped":   dropped,
        "raw":       raw,
    }

# ---------------------------------------------------------------------------
# Per-vault sanitize
# ---------------------------------------------------------------------------
def sanitize_vault(vault, variants, pipeline_start, all_pii_findings, all_redaction_findings):
    log_separator("=")
    log("HEAD", f"VAULT: {vault}")
    log_separator("=")

    notes_processed = 0
    notes_skipped   = 0
    vault_chars_in  = 0
    vault_chars_out = 0
    vault_parents   = 0

    last_seq, seq_rev = get_last_seq(vault)
    log("INFO", f"Last sequence:  {str(last_seq)[:60]}")
    log("INFO", f"Ollama timeout: {OLLAMA_TIMEOUT}s")

    log("INFO", "Fetching changes from CouchDB...")
    changes_url = (f"{COUCHDB_BASE}/{vault}/_changes"
                   f"?since={last_seq}&include_docs=true")
    try:
        changes      = couch_request("GET", changes_url)
        results      = changes.get("results", [])
        new_last_seq = changes.get("last_seq", last_seq)
    except Exception as e:
        log("ERROR", f"CouchDB unreachable fetching changes for {vault}: {e}")
        log("ERROR", "Pipeline stopping — will retry tomorrow.")
        send_error_alert(f"CouchDB unreachable fetching changes: {e}", vault, "changes feed", RUN_ID, pipeline_start)
        return False

    change_seq_map = {}
    for change in results:
        doc = change.get("doc", {})
        if doc:
            change_seq_map[doc.get("_id", "")] = change.get("seq", new_last_seq)

    notes_to_process = [
        change["doc"] for change in results
        if "doc" in change
        and change["doc"].get("type") in ("plain", "newnote")
        and not change["doc"].get("deleted")
        and not change["doc"].get("_deleted")
        and change["doc"].get("children")
        and change["doc"].get("path", "").endswith(".md")
    ]

    log("DATA", f"Total changes:     {len(results)}")
    log("DATA", f"Notes to process:  {len(notes_to_process)}")
    for n in notes_to_process:
        log("DATA", f"  → {n.get('path', n['_id'])}")

    if not notes_to_process:
        log("INFO", "Nothing to process.")
        seq_rev = save_seq_checkpoint(vault, new_last_seq, pipeline_start, seq_rev)
        log("OK", f"Sequence updated: {str(new_last_seq)[:60]}")
        return True

    for i, doc in enumerate(notes_to_process, 1):
        note_start = now()
        path       = doc.get("path", doc["_id"])
        doc_id     = doc["_id"]
        note_rev   = doc.get("_rev", "unknown")
        children   = doc.get("children", [])
        ctime_ms   = doc.get("ctime")
        mtime_ms   = doc.get("mtime")
        note_seq   = change_seq_map.get(doc_id, new_last_seq)

        log_separator()
        log("HEAD", f"NOTE {i}/{len(notes_to_process)}: {path}")
        log_separator()
        log("DATA", f"doc_id:          {doc_id}")
        log("DATA", f"rev:             {note_rev}")
        log("DATA", f"vault:           {vault}")
        log("DATA", f"size:            {doc.get('size', 'unknown')} bytes")
        log("DATA", f"livesync_chunks: {len(children)}")
        log("DATA", f"ctime:           {format_date(ctime_ms)}")
        log("DATA", f"mtime:           {format_date(mtime_ms)}")

        # ── Step 1: Reassemble LiveSync chunks ──────────────────────────────
        log("INFO", "Step 1: Reassembling LiveSync chunks...")
        try:
            chunks = get_chunks(doc, db=vault)
        except Exception as e:
            log("ERROR", f"CouchDB error fetching chunks: {e}")
            log("ERROR", "Pipeline stopping — this note and remainder will reprocess tomorrow.")
            send_error_alert(f"CouchDB error fetching chunks: {e}", vault, path, RUN_ID, pipeline_start)
            return False

        if chunks is None:
            log("ERROR", f"Chunks missing — {path} not fully synced to CouchDB.")
            log("ERROR", "Pipeline stopping — this note and remainder will reprocess tomorrow.")
            send_error_alert("Chunks missing — note not fully synced to CouchDB", vault, path, RUN_ID, pipeline_start)
            return False

        if not chunks:
            # L3: an empty note (no chunks) is "nothing to embed", not a failure —
            # treat it exactly like the empty-after-redaction case below
            # (skip + clear stale parents + checkpoint + continue) instead of the
            # old fatal return, which was the same poison-pill shape #1 fixed one
            # step later. Currently unreachable (the changes filter requires
            # truthy children), but making the two empty paths identical means
            # they can't diverge if that filter ever changes.
            log("WARN", f"No chunks found — {path} is empty. Skipping (nothing to embed).")
            try:
                delete_existing_parents(doc_id)
            except Exception as e:
                log("ERROR", f"CouchDB error clearing stale parents for empty note: {e}")
                log("ERROR", "Pipeline stopping — this note and remainder will reprocess tomorrow.")
                send_error_alert(f"CouchDB error clearing stale parents: {e}", vault, path, RUN_ID, pipeline_start)
                return False
            try:
                seq_rev = save_seq_checkpoint(vault, note_seq, pipeline_start, seq_rev)
                log("OK", f"Sequence checkpointed (empty note skipped): {str(note_seq)[:60]}")
            except Exception as e:
                log("ERROR", f"CouchDB error saving checkpoint: {e}")
                log("ERROR", "Pipeline stopping — this note will reprocess tomorrow.")
                send_error_alert(f"CouchDB error saving checkpoint: {e}", vault, path, RUN_ID, pipeline_start)
                return False
            notes_skipped += 1
            continue

        content  = "".join(chunk.get("data", "") for chunk in chunks)
        chars_in = len(content)
        vault_chars_in += chars_in
        log("OK", f"Reassembled: {len(chunks)} chunk(s)  {chars_in} chars total")

        # ── Step 2: Context redaction ───────────────────────────────────────
        log("INFO", "Step 2: Applying context redactions...")
        redacted_content, redacted_items = apply_context_redactions(content, variants)

        if redacted_items:
            log("OK", f"{len(redacted_items)} redaction(s) applied:")
            for item in redacted_items:
                log("DATA", f"  {item['masked']}", indent=2)
            all_redaction_findings.append({
                "vault": vault,
                "path":  path,
                # M1/M2: carry only length + occurrence count to the Slack summary
                # — never word_before/word_after (an adjacent secret) and never a
                # char prefix of the value.
                "items": [
                    {
                        "length": len(item.get("value", "")),
                        "count":  item.get("count", 1),
                    }
                    for item in redacted_items
                ]
            })
        else:
            log("OK", "No context matches found — content unchanged.")

        chars_after = len(redacted_content)
        log("DATA",
            f"chars before: {chars_in}  "
            f"chars after: {chars_after}  "
            f"delta: {chars_after - chars_in}")

        # ── Step 3: PII detection — full note, never per-parent ─────────────
        unknown_pii = []
        if SANITIZE_SKIP_LLM:
            log("SKIP", "Step 3: PII scan skipped — SANITIZE_SKIP_LLM=true")
            log("INFO", "Context redaction (Step 2) still applied — known PII masked.")
        elif check_skip_pii(redacted_content):
            log("SKIP", "Step 3: PII scan skipped — skip_pii:true in frontmatter")
            log("INFO", "Context redaction (Step 2) still applied — known PII masked.")
        else:
            log("INFO", f"Step 3: PII detection via {SANITIZE_MODEL}  "
                        f"full note  {chars_after} chars  timeout:{OLLAMA_TIMEOUT}s...")
            try:
                if chars_after > PII_SCAN_CHAR_BUDGET:
                    log("WARN", f"Note ({chars_after} chars) likely exceeds the "
                                f"{OLLAMA_NUM_CTX}-token scan window (~{PII_SCAN_CHAR_BUDGET} "
                                f"chars) — tail may NOT be scanned for unknown PII.")
                    slack_alert(
                        f"⚠️ *Sanitize — note may be truncated during PII scan*  run: `{RUN_ID}`\n"
                        f"*{path}*  (vault: {vault})\n"
                        f"{chars_after} chars likely exceeds the ~{PII_SCAN_CHAR_BUDGET}-char "
                        f"scan window (num_ctx {OLLAMA_NUM_CTX}); the tail may not be checked "
                        f"for unknown PII. Known-PII context redaction still applied to the "
                        f"whole note."
                    )
                pii_result = detect_pii(redacted_content)
                dropped = pii_result.get("dropped", 0)
                if pii_result.get("pii_found"):
                    for item in pii_result.get("items", []):
                        value = item.get("value", "")
                        if value and "***" not in value and "[" not in value:
                            unknown_pii.append(item)

                # M3: record a finding when there are unknown PII items OR when the
                # model flagged PII we couldn't parse (dropped > 0). A dropped-only
                # note must still reach the Slack summary — silently checkpointing it
                # "clean" is exactly the M3 failure mode.
                if unknown_pii or dropped:
                    if unknown_pii:
                        log("WARN", f"{len(unknown_pii)} unknown PII item(s) detected:")
                    note_finding = {
                        "vault":   vault,
                        "path":    path,
                        "doc_id":  doc_id,
                        "items":   [],
                        "dropped": dropped,   # M3: unparseable flagged ITEM lines
                    }
                    for item in unknown_pii:
                        masked = mask_value(item.get("value", ""))
                        log("WARN", f"  [{item.get('type')}] {masked}", indent=2)
                        note_finding["items"].append({
                            "type":   item.get("type", "UNKNOWN"),
                            "masked": masked
                        })
                    all_pii_findings.append(note_finding)
                    log("INFO", "PII finding recorded for end-of-run Slack summary.")
                else:
                    log("OK", "No unknown PII detected.")

            except (urllib.error.URLError, TimeoutError, OSError) as e:
                log("ERROR", f"{SANITIZE_MODEL} unavailable or timed out: {e}")
                log("ERROR", "Pipeline stopping — this note and remainder will reprocess tomorrow.")
                send_error_alert(f"Ollama unavailable or timed out: {e}", vault, path, RUN_ID, pipeline_start)
                return False

            except Exception as e:
                log("ERROR", f"Unexpected error during PII detection: {e}")
                log("ERROR", "Pipeline stopping — this note and remainder will reprocess tomorrow.")
                send_error_alert(f"Unexpected PII detection error: {e}", vault, path, RUN_ID, pipeline_start)
                return False

        # ── Step 4: Split into parent chunks ────────────────────────────────
        log("INFO", "Step 4: Splitting into parent chunks...")
        title   = extract_title(redacted_content, doc_id)
        # Optional frontmatter context — embed.py prepends these to every child's
        # embedding header so a note is findable by attendee/topic. Frontmatter is
        # preserved verbatim through redaction (Fix 40), so redacted_content carries
        # the same values as the raw note.
        attendees = parse_frontmatter_list(redacted_content, "attendees")
        topics    = parse_frontmatter_list(redacted_content, "topics")
        # (content, overlap_prefix_len) per parent — the overlap length is
        # stored on each parent_chunk so get_note can strip it on reassembly.
        parents = split_into_parents_with_overlap(redacted_content)

        log("OK",   f"Title extracted:  {title}")
        if attendees or topics:
            log("DATA", f"frontmatter:      attendees={attendees}  topics={topics}")
        log("DATA", f"ctime:            {format_date(ctime_ms)}")
        log("DATA", f"mtime:            {format_date(mtime_ms)}")
        log("OK",   f"Parents created:  {len(parents)}")
        for j, (p_content, p_overlap) in enumerate(parents):
            log("DATA", f"  Parent {j}: {len(p_content)} chars "
                        f"(overlap {p_overlap})", indent=2)

        if not parents:
            # An empty/whitespace-only note (or one whose content redacts away to
            # whitespace) is NOT an error — it is "nothing to embed", exactly how
            # LiveSync itself stores it (an empty note has zero chunks) and how
            # embed.py treats an empty parent (skip + continue). Treating it as a
            # fatal stop wedged the entire pipeline: the per-note checkpoint below
            # was never reached, so the seq never advanced and every later run
            # re-fetched this same note, failed identically, and blocked it AND
            # all notes after it indefinitely (a poison pill). Instead: clear any
            # stale parents left by a prior non-empty version of this note (so an
            # emptied note's old parent_chunk docs go, and cleanup.py Mode 2 reaps
            # the now-orphaned Qdrant vectors on its next run), advance the
            # checkpoint past this note, and continue. No failure alert — this is
            # routine, not a failure.
            log("WARN", f"No parents produced — content empty/whitespace after redaction "
                        f"for {path}. Skipping (nothing to embed).")
            try:
                delete_existing_parents(doc_id)
            except Exception as e:
                log("ERROR", f"CouchDB error clearing stale parents for empty note: {e}")
                log("ERROR", "Pipeline stopping — this note and remainder will reprocess tomorrow.")
                send_error_alert(f"CouchDB error clearing stale parents: {e}", vault, path, RUN_ID, pipeline_start)
                return False
            try:
                seq_rev = save_seq_checkpoint(vault, note_seq, pipeline_start, seq_rev)
                log("OK", f"Sequence checkpointed (empty note skipped): {str(note_seq)[:60]}")
            except Exception as e:
                log("ERROR", f"CouchDB error saving checkpoint: {e}")
                log("ERROR", "Pipeline stopping — this note will reprocess tomorrow.")
                send_error_alert(f"CouchDB error saving checkpoint: {e}", vault, path, RUN_ID, pipeline_start)
                return False
            notes_skipped += 1
            continue

        # Write-time exactness gate: the parents must reassemble to the exact
        # redacted content before we store them, so get_note can return the note
        # byte-for-byte. This never fires for correct code (split_raw is lossless
        # and apply_overlap records exact lengths — proven by the round-trip fuzz
        # in the test suites); it is a fail-closed tripwire against any future
        # regression in the split code, keeping non-reassemblable parents out of
        # pipeline-state entirely.
        recon = reconstruct_from_parents(parents)
        if recon != redacted_content:
            # Pinpoint the first divergence for diagnosis — offset + the two code
            # points only (NOT the surrounding content), so a pasted log identifies
            # the bug (usually a separator mishandled at a boundary) without leaking
            # note text.
            _n   = min(len(recon), len(redacted_content))
            _div = next((k for k in range(_n) if recon[k] != redacted_content[k]), _n)
            _exp = f"U+{ord(redacted_content[_div]):04X}" if _div < len(redacted_content) else "<end>"
            _got = f"U+{ord(recon[_div]):04X}"            if _div < len(recon)            else "<end>"
            _structure = [(len(c), ol) for c, ol in parents]
            log("ERROR", f"Parent split is NOT byte-exact for {path} — refusing to write "
                         f"(bug in the parent-split code).")
            log("ERROR", f"reconstructed {len(recon)} chars vs redacted {len(redacted_content)} chars; "
                         f"first divergence at offset {_div} (expected {_exp}, got {_got})", indent=2)
            log("ERROR", f"parents (len, overlap_prefix_len): {_structure}", indent=2)
            log("ERROR", "Pipeline stopping — this note and remainder will reprocess tomorrow.")
            send_error_alert(f"Parent split not byte-exact for {path}: recon {len(recon)} vs "
                             f"{len(redacted_content)} chars, first diff at offset {_div}",
                             vault, path, RUN_ID, pipeline_start)
            return False

        # ── Step 5: Write parents to PIPELINE_DB ────────────────────────────
        log("INFO", f"Step 5: Writing parent chunks to {PIPELINE_DB}...")
        try:
            parent_ids, chars_out = write_parents_to_couchdb(
                doc_id, vault, path, parents, ctime_ms, mtime_ms,
                title, pipeline_start, attendees=attendees, topics=topics
            )
            vault_chars_out += chars_out
            vault_parents   += len(parent_ids)
        except Exception as e:
            log("ERROR", f"CouchDB error writing parents: {e}")
            log("ERROR", "Pipeline stopping — this note and remainder will reprocess tomorrow.")
            send_error_alert(f"CouchDB error writing parents: {e}", vault, path, RUN_ID, pipeline_start)
            return False

        # ── Step 6: Save per-note sequence checkpoint ────────────────────────
        try:
            seq_rev = save_seq_checkpoint(vault, note_seq, pipeline_start, seq_rev)
            log("OK", f"Sequence checkpointed: {str(note_seq)[:60]}")
        except Exception as e:
            log("ERROR", f"CouchDB error saving checkpoint: {e}")
            log("ERROR", "Pipeline stopping — this note will reprocess tomorrow.")
            send_error_alert(f"CouchDB error saving checkpoint: {e}", vault, path, RUN_ID, pipeline_start)
            return False

        # ── Note summary ─────────────────────────────────────────────────────
        note_duration = (now() - note_start).total_seconds()
        log("DATA", f"chars_in:         {chars_in}")
        log("DATA", f"chars_out:        {chars_out}")
        log("DATA", f"parents_written:  {len(parent_ids)}")
        log("DATA", f"unknown_pii:      {len(unknown_pii)}")
        log("DATA", f"checkpointed:     True")
        log("DATA", f"duration:         {format_duration(note_duration)}")
        log("OK",   f"Note complete: {path}")

        notes_processed += 1

    log("DATA", f"vault: {vault}")
    log("DATA", f"  notes_processed: {notes_processed}",  indent=2)
    log("DATA", f"  notes_skipped:   {notes_skipped} (empty/whitespace)", indent=2)
    log("DATA", f"  chars_in:        {vault_chars_in}",   indent=2)
    log("DATA", f"  chars_out:       {vault_chars_out}",  indent=2)
    log("DATA", f"  parents_written: {vault_parents}",    indent=2)

    return True

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    pipeline_start = now()

    log_separator("=")
    log("HEAD", "SANITIZE PIPELINE — PII Detection, Redaction, Parent Chunking")
    log_separator("=")
    log("DATA", f"run_id:            {RUN_ID}")
    log("DATA", f"started:           {pipeline_start.strftime('%Y-%m-%d %H:%M:%S UTC')}")
    log("DATA", f"vaults:            {', '.join(VAULTS)}")
    log("DATA", f"private_vault:     {PRIVATE_VAULT_DB}  (excluded — never processed)")
    log("DATA", f"sanitize_model:    {SANITIZE_MODEL}")
    log("DATA", f"skip_llm_pii:      {SANITIZE_SKIP_LLM}  (set SANITIZE_SKIP_LLM=true to skip phi4-mini)")
    log("DATA", f"ollama:            {OLLAMA_BASE}")
    log("DATA", f"ollama_timeout:    {OLLAMA_TIMEOUT}s")
    log("DATA", f"couchdb:           {COUCHDB_BASE}")
    log("DATA", f"pipeline_db:       {PIPELINE_DB}")
    log("DATA", f"parent_size:       {CHUNK_PARENT_SIZE} chars")
    log("DATA", f"parent_overlap:    {CHUNK_PARENT_OVERLAP} chars ({CHUNK_PARENT_OVERLAP*100//CHUNK_PARENT_SIZE}%)")
    log("DATA", f"parent_min:        {CHUNK_PARENT_MIN_SIZE} chars")
    log("DATA", f"checkpointing:     per-note — exit immediately on any error")
    log("DATA", f"pii_scan:          full note — skip with skip_pii:true in frontmatter")
    log("DATA", f"vault_writeback:   disabled — vault metadata docs never modified")
    log("DATA", f"slack:             redaction summary + PII summary + early-exit error alerts")
    if SANITIZE_SKIP_LLM:
        log("DATA", f"warmup:            disabled — SANITIZE_SKIP_LLM=true")
    else:
        log("DATA", f"warmup:            enabled — {SANITIZE_MODEL} warmed before first note")

    log_separator()
    log("INFO", "Loading redaction context from private-vault...")
    variants = load_redaction_context()
    log("OK", f"Redaction context ready  match variants: {len(variants)}")

    log_separator()
    if SANITIZE_SKIP_LLM:
        log("INFO", "SANITIZE_SKIP_LLM=true — skipping Ollama warmup.")
    else:
        if not warmup_ollama():
            log("ERROR", "Ollama warmup failed — pipeline cannot run PII detection.")
            log("ERROR", "Set SANITIZE_SKIP_LLM=true to skip phi4-mini, or fix Ollama and retry.")
            send_error_alert("Ollama warmup timed out or failed", "all", "warmup", RUN_ID, pipeline_start)
            sys.exit(1)

    all_pii_findings       = []
    all_redaction_findings = []
    pipeline_ok            = True

    for vault in VAULTS:
        ok = sanitize_vault(vault, variants, pipeline_start, all_pii_findings, all_redaction_findings)
        if not ok:
            pipeline_ok = False
            break

    log_separator()
    log("INFO", "Sending end-of-run redaction summary...")
    send_redaction_summary_alert(all_redaction_findings, RUN_ID, pipeline_start)

    log("INFO", "Sending end-of-run PII summary...")
    send_pii_summary_alert(all_pii_findings, RUN_ID, pipeline_start)

    pipeline_duration = (now() - pipeline_start).total_seconds()
    log_separator("=")
    log("HEAD", "PIPELINE SUMMARY")
    log_separator("=")
    log("DATA", f"run_id:            {RUN_ID}")
    log("DATA", f"redactions:        {len(all_redaction_findings)} note(s) with redaction(s) applied")
    log("DATA", f"pii_findings:      {len(all_pii_findings)} note(s) with unknown PII")
    log("DATA", f"total_duration:    {format_duration(pipeline_duration)}")

    if pipeline_ok:
        log_separator("=")
        log("OK", "Done.")
    else:
        log_separator("=")
        log("ERROR", "Pipeline exited early — see above for details.")
        sys.exit(1)

if __name__ == "__main__":
    main()
