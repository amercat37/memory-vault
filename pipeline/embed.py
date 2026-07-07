#!/usr/bin/env python3
"""
embed.py — Child Chunking, Embedding, and Qdrant Upsert
---------------------------------------------------------
Reads parent chunks from PIPELINE_DB where embedded:false,
splits each parent into child chunks, embeds each child via
the configured embedding provider, and upserts child vectors
to Qdrant.

Runs after sanitize.py as part of the nightly pipeline:
  sanitize.py  →  embed.py  →  cleanup.py

Pipeline flow per parent chunk:
  1. Query pipeline-state for type:parent_chunk + embedded:false
  2. Delete any existing Qdrant vectors for this parent (stale from prior run)
  3. Split parent content into child chunks
  4. Prepend metadata header to each child
  5. Embed each child via configured provider (Ollama or OpenAI)
  6. Upsert child vector + payload to Qdrant
  7. Mark parent embedded:true immediately after all children upserted

embedded:true is set per parent as soon as it completes — not at end of
script. If embed.py crashes mid-run, completed parents stay embedded:true
and are skipped on the next run. Remaining parents stay embedded:false
and are picked up automatically.

Embedding providers (configured in .env):
  EMBEDDING_PROVIDER=ollama        local, private, 768 dims
  EMBEDDING_PROVIDER=openai        cloud, higher quality, 1536 dims

Error handling:
  Any unrecoverable error → log ERROR + Slack alert + sys.exit(1)
  Next run will retry from the last incomplete parent.

Child chunking:
  Size:     CHUNK_CHILD_SIZE     (800 chars ≈ 200 tokens)
  Overlap:  CHUNK_CHILD_OVERLAP  (120 chars, 15%)
  Minimum:  CHUNK_CHILD_MIN_SIZE (400 chars — merge last if smaller)
  Children carved from parent content only, never cross parent boundaries.
  Last small child merged into previous (enforce_minimum — BY DESIGN).

Child embedding text format:
  {ctime} (created) | {mtime} (modified) | {title} | {doc_id}

  {child content}

Qdrant point payload:
  doc_id, parent_id, vault, ctime, mtime, child_index

Point ID:
  Stable SHA256-based integer: SHA256(vault:doc_id:parent:N:child:M)[:6 bytes]
  Re-embedding same parent+child always produces same point ID → upsert
  overwrites cleanly, no duplicates.
"""

import os
import sys
import json
import uuid
import hashlib
import urllib.request
import urllib.error
import urllib.parse
import base64
import datetime
import re

from secret_reader import read_secret
# Shared recursive splitter — identical logic to sanitize.py's parent split, so
# child chunking now "functions like the parent" (soft size limit, overlap always
# present, single overlap pass, clean merges).
from text_split import split_text_with_overlap
# Shared transient-error retry (5xx/429/timeouts) — wraps the embedding-provider
# call so a transient OpenAI 5xx/429 or an Ollama blip no longer kills the run.
from retry_util import call_with_retry, parse_delays

# ---------------------------------------------------------------------------
# Config — from environment (12-factor). Inside the container, docker-compose
# env_file populates os.environ before startup. Secrets come from
# secret_reader.py which checks _FILE variants first.
# ---------------------------------------------------------------------------
COUCHDB_BASE      = os.environ.get("COUCHDB_BASE", "http://memory-vault-couchdb:5984")
OLLAMA_BASE       = os.environ.get("OLLAMA_BASE", "http://memory-vault-ollama:11434")
QDRANT_URL        = os.environ.get("QDRANT_URL", "http://memory-vault-qdrant:6333")
QDRANT_COLLECTION = os.environ.get("QDRANT_COLLECTION", "memory_vault")

VAULT_MY          = os.environ["VAULT_MY"]
VAULT_LLM         = os.environ["VAULT_LLM"]
PIPELINE_DB       = os.environ["PIPELINE_DB"]
SLACK_WEBHOOK     = read_secret("SLACK_WEBHOOK", default="")

PIPELINE_USER     = os.environ["PIPELINE_USER"]
PIPELINE_PASSWORD = read_secret("PIPELINE_PASSWORD")

# Timeout for CouchDB and Qdrant HTTP calls — 30s is generous for local services
COUCH_QDRANT_TIMEOUT = int(os.environ.get("COUCH_QDRANT_TIMEOUT", 30))

# Vaults to embed — same two as sanitize.py
VAULTS = [VAULT_MY, VAULT_LLM]

# Embedding provider
EMBEDDING_PROVIDER   = os.environ.get("EMBEDDING_PROVIDER", "ollama")
EMBEDDING_MODEL      = os.environ.get("EMBEDDING_MODEL", "nomic-embed-text")
EMBEDDING_DIMENSIONS = int(os.environ.get("EMBEDDING_DIMENSIONS", 768))
OPENAI_API_KEY       = read_secret("OPENAI_API_KEY", default="")
OLLAMA_TIMEOUT       = int(os.environ.get("OLLAMA_TIMEOUT", 600))

# Retry backoff for the embedding-provider call. 4 retries (5 total attempts)
# across up to 225s: 15 → 30 → 60 → 120s. Tuned for an external provider — long
# enough to ride out a transient OpenAI 5xx or a rate-limit window, while a
# permanent 4xx (bad key/request) is never retried (see retry_util.classify).
# Comma-separated seconds, env-overridable; a malformed value falls back to the
# default rather than disabling retry.
EMBED_RETRY_DELAYS   = parse_delays(os.environ.get("EMBED_RETRY_DELAYS"),
                                    [15, 30, 60, 120])

# Child chunk config — all in characters
CHUNK_CHILD_SIZE     = int(os.environ.get("CHUNK_CHILD_SIZE",     800))
CHUNK_CHILD_OVERLAP  = int(os.environ.get("CHUNK_CHILD_OVERLAP",  120))
CHUNK_CHILD_MIN_SIZE = int(os.environ.get("CHUNK_CHILD_MIN_SIZE", 400))

# Startup validation — catch misconfigured chunk settings before any work is done
if CHUNK_CHILD_OVERLAP >= CHUNK_CHILD_SIZE:
    print(
        f"ERROR: CHUNK_CHILD_OVERLAP ({CHUNK_CHILD_OVERLAP}) must be less than "
        f"CHUNK_CHILD_SIZE ({CHUNK_CHILD_SIZE}). "
        f"Check your .env configuration.",
        file=sys.stderr
    )
    sys.exit(1)
if CHUNK_CHILD_MIN_SIZE >= CHUNK_CHILD_SIZE:
    print(
        f"ERROR: CHUNK_CHILD_MIN_SIZE ({CHUNK_CHILD_MIN_SIZE}) must be less than "
        f"CHUNK_CHILD_SIZE ({CHUNK_CHILD_SIZE}). "
        f"Check your .env configuration.",
        file=sys.stderr
    )
    sys.exit(1)

# Separators + the recursive splitter now live in text_split.py (shared with
# sanitize.py). See split_into_children below.

# ---------------------------------------------------------------------------
# Run ID — unique per execution, stored on embedded:true docs for correlation
# ---------------------------------------------------------------------------
RUN_ID = str(uuid.uuid4())[:8]

# ---------------------------------------------------------------------------
# Logging — timestamped, same style as sanitize.py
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

def _log_embed_retry(attempt, total, wait, exc):
    # Called by call_with_retry before each backoff sleep so a transient failure
    # and its retry are visible in the log (not silently swallowed).
    log("WARN",
        f"Embedding call failed (attempt {attempt}/{total}): {exc} — "
        f"retrying in {wait:.0f}s...", indent=2)

# ---------------------------------------------------------------------------
# Timing helpers
# ---------------------------------------------------------------------------
def now():
    return datetime.datetime.now(datetime.timezone.utc)

def format_duration(seconds):
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m {seconds % 60:.1f}s"

# ---------------------------------------------------------------------------
# HTTP helpers — CouchDB
# ---------------------------------------------------------------------------
credentials   = base64.b64encode(f"{PIPELINE_USER}:{PIPELINE_PASSWORD}".encode()).decode()
couch_headers = {
    "Authorization": f"Basic {credentials}",
    "Content-Type":  "application/json"
}

def encode_doc_id(doc_id):
    return urllib.parse.quote(doc_id, safe="")

# The ONE reserved excluded token (segment 1, lowercased). A note whose first
# path segment is exactly this is hidden from default search (see the MCP
# server's search filter). doc_id is already path.lower(), so facets are
# case-normalized — reserve exactly this spelling.
ARCHIVED_ROOT = "archived"

def derive_facets(doc_id):
    """Derive (root, category) keyword facets from a doc_id (a lowercased path).

    root     = path segment 1 (the top-level folder), e.g. "projects", "archived".
    category = path segment 2, but ONLY when it is a folder — i.e. when at least
               one more segment follows it. A note directly under a root
               ("projects/memory-vault.md") has NO category folder → None.

    Examples:
      "projects/memory-vault.md"              -> ("projects", None)
      "projects/synthetic data gen/notes.md"  -> ("projects", "synthetic data gen")
      "daily/2026/06/27/note.md"               -> ("daily", "2026")
      "archived/onenote/old/foo.md"            -> ("archived", "onenote")
      ""                                       -> ("", None)

    doc_id is already case-normalized (path.lower()), so no lowercasing here.
    """
    parts = [seg for seg in str(doc_id).split("/") if seg]
    if not parts:
        return "", None
    root = parts[0]
    category = parts[1] if len(parts) >= 3 else None
    return root, category

def couch_request(method, url, data=None):
    body = json.dumps(data).encode() if data else None
    req  = urllib.request.Request(url, data=body, headers=couch_headers, method=method)
    with urllib.request.urlopen(req, timeout=COUCH_QDRANT_TIMEOUT) as resp:
        return json.loads(resp.read())

# Page size for paginated Mango scans. CouchDB returns a `bookmark` with every
# _find response; passing it back fetches the next page. couch_find_all loops
# until a short/empty page so a result set larger than one page is never
# silently truncated — the old callers used a flat limit:10000 with no paging,
# which would drop docs past 10k (and make cleanup's orphan scan miss orphans).
COUCH_FIND_PAGE_SIZE = int(os.environ.get("COUCH_FIND_PAGE_SIZE", 2000))

def couch_find_all(db, selector, fields=None, page_size=COUCH_FIND_PAGE_SIZE):
    docs     = []
    bookmark = None
    while True:
        query = {"selector": selector, "limit": page_size}
        if fields is not None:
            query["fields"] = fields
        if bookmark is not None:
            query["bookmark"] = bookmark
        result   = couch_request("POST", f"{COUCHDB_BASE}/{db}/_find", query)
        page     = result.get("docs", [])
        docs.extend(page)
        bookmark = result.get("bookmark")
        # A page shorter than page_size is the last one. CouchDB still returns a
        # bookmark there, so also stop if it ever omits one (defensive).
        if len(page) < page_size or not bookmark:
            break
    return docs

# ---------------------------------------------------------------------------
# HTTP helpers — Qdrant
# ---------------------------------------------------------------------------
qdrant_headers = {"Content-Type": "application/json"}

def qdrant_request(method, path, data=None):
    url  = f"{QDRANT_URL}{path}"
    body = json.dumps(data).encode() if data else None
    req  = urllib.request.Request(url, data=body, headers=qdrant_headers, method=method)
    with urllib.request.urlopen(req, timeout=COUCH_QDRANT_TIMEOUT) as resp:
        return json.loads(resp.read())

def get_qdrant_point_count():
    try:
        result = qdrant_request("GET", f"/collections/{QDRANT_COLLECTION}")
        return result.get("result", {}).get("points_count", "unknown")
    except Exception:
        return "unknown"

def ensure_datetime_payload_indexes():
    try:
        result = qdrant_request("GET", f"/collections/{QDRANT_COLLECTION}")
        existing_schema = result.get("result", {}).get("payload_schema", {})
    except Exception as e:
        log("WARN", f"Could not check existing payload indexes: {e} — skipping index setup.")
        return

    for field in ("ctime", "mtime"):
        if field in existing_schema:
            log("OK", f"Payload index already exists for '{field}'.", indent=2)
            continue
        try:
            qdrant_request(
                "PUT",
                f"/collections/{QDRANT_COLLECTION}/index",
                {"field_name": field, "field_schema": "datetime"}
            )
            log("OK", f"Created datetime payload index for '{field}'.", indent=2)
        except Exception as e:
            log("WARN", f"Could not create payload index for '{field}': {e}", indent=2)

def ensure_keyword_payload_indexes():
    """Create exact-match keyword indexes for the faceted-scoping fields
    (vault / root / category) so the MCP server can pre-filter search by them
    efficiently. Idempotent — skips any field that's already indexed. Without
    these, Qdrant still filters keyword fields (just less efficiently), so this
    is a performance/scale measure, not a correctness one."""
    try:
        result = qdrant_request("GET", f"/collections/{QDRANT_COLLECTION}")
        existing_schema = result.get("result", {}).get("payload_schema", {})
    except Exception as e:
        log("WARN", f"Could not check existing payload indexes: {e} — skipping keyword index setup.")
        return

    for field in ("vault", "root", "category"):
        if field in existing_schema:
            log("OK", f"Keyword payload index already exists for '{field}'.", indent=2)
            continue
        try:
            qdrant_request(
                "PUT",
                f"/collections/{QDRANT_COLLECTION}/index",
                {"field_name": field, "field_schema": "keyword"}
            )
            log("OK", f"Created keyword payload index for '{field}'.", indent=2)
        except Exception as e:
            log("WARN", f"Could not create keyword payload index for '{field}': {e}", indent=2)

# ---------------------------------------------------------------------------
# Slack alert
# ---------------------------------------------------------------------------
def send_error_alert(error_msg, vault, step, pipeline_start):
    duration = format_duration((now() - pipeline_start).total_seconds())
    message  = (
        f"✗ embed.py failed\n"
        f"  vault:    {vault}\n"
        f"  step:     {step}\n"
        f"  error:    {error_msg}\n"
        f"  run_id:   {RUN_ID}\n"
        f"  elapsed:  {duration}\n"
        f"  action:   fix error and rerun — incomplete parents stay embedded:false"
    )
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
            log("OK", "Slack error alert sent.")
    except Exception as e:
        log("ERROR", f"Slack alert failed: {e}")

# ---------------------------------------------------------------------------
# Child chunking — thin wrapper over the shared splitter (text_split.py)
# ---------------------------------------------------------------------------
def split_into_children(parent_content):
    """Split a parent's content into child chunks for embedding, using the SAME
    logic as the parent split (soft size limit, overlap ALWAYS present, single
    overlap pass, clean min-size merges). Children are embedded-only and never
    reassembled, so we take content only and DISCARD the per-piece overlap length
    - the overlap exists purely to carry neighbour context into each child's
    vector. Empty/whitespace-only content yields zero children."""
    return [content for content, _ in split_text_with_overlap(
        parent_content, CHUNK_CHILD_SIZE, CHUNK_CHILD_OVERLAP, CHUNK_CHILD_MIN_SIZE)]

# ---------------------------------------------------------------------------
# Child embedding text — prepend metadata header
# ---------------------------------------------------------------------------
def _date_only(s):
    # "2026-06-12T12:44:38Z" -> "2026-06-12"; "2026-06-12" -> "2026-06-12";
    # "unknown" / any non-date string -> returned unchanged.
    if isinstance(s, str) and len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return s

def make_embedding_text(child_content, ctime, mtime, title, doc_id,
                        attendees=None, topics=None):
    # L5e: the embedding header carries DATE ONLY (no time). ctime/mtime are full
    # RFC3339 datetimes everywhere else now (payload, get_note, search), but the
    # time-of-day here is the file-write/sync time — semantic noise for the
    # embedding model vs. the date. The structured Qdrant payload keeps the full
    # datetime for range filtering; only this natural-language header is trimmed.
    header = (f"{_date_only(ctime)} (created) | {_date_only(mtime)} (modified) | "
              f"{title} | {doc_id}")
    # Optional frontmatter context (attendees/topics), embedded in EVERY child so a
    # note is findable by attendee or topic even when those aren't in the title or
    # body. Appended ONLY when present — untagged notes are byte-identical to before,
    # so there is no dilution unless you opt in per note. Populate the frontmatter
    # with the associations the title does NOT already carry.
    if attendees:
        header += " | Attendees: " + ", ".join(attendees)
    if topics:
        header += " | Topics: " + ", ".join(topics)
    return f"{header}\n\n{child_content}"

# ---------------------------------------------------------------------------
# Date conversion — for Qdrant payload range filtering
# ---------------------------------------------------------------------------
def _dt_to_qdrant(p):
    # Build the RFC 3339 string by hand. strftime("%Y") is platform-dependent
    # for years < 1000 (may emit 1-3 digits), which would produce a non-RFC3339
    # value Qdrant's datetime index rejects. Manual zero-padding guarantees a
    # 20-char "YYYY-MM-DDTHH:MM:SSZ" regardless of year.
    return (f"{p.year:04d}-{p.month:02d}-{p.day:02d}"
            f"T{p.hour:02d}:{p.minute:02d}:{p.second:02d}Z")

def to_qdrant_datetime(date_str):
    # Normalize a stored date string to RFC 3339 for Qdrant's datetime index,
    # or None if unparseable. Accepts BOTH shapes so nothing already stored
    # breaks when format_date switched to full timestamps:
    #   new     "2026-06-24T13:45:30Z"   (format_date today)
    #   legacy  "2026-06-24"             (parent_chunk docs from before #15)
    # Stays deliberately strict (exact strptime formats only, no lenient
    # fromisoformat) so trailing/leading whitespace and odd separators are
    # still rejected, matching the validation contract in client.py.
    if not date_str or date_str == "unknown":
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
        try:
            return _dt_to_qdrant(datetime.datetime.strptime(date_str, fmt))
        except (ValueError, TypeError):
            continue
    return None

def resolve_qdrant_datetime(primary, sanitized_at, embed_now_iso):
    # #16: a note must never be invisible to date-filtered search. Resolve in
    # order: the note's own date → sanitized_at (when the pipeline first saw
    # the note) → embed-time now. The first two are real timestamps; now() is
    # a last resort that in practice never fires, since sanitize.py stamps
    # sanitized_at on every parent doc. sanitized_at is written via
    # datetime.isoformat() ("...T..+00:00", possibly with microseconds), which
    # to_qdrant_datetime's strict parser won't accept — so parse it leniently
    # here, isolated to this fallback path only.
    result = to_qdrant_datetime(primary)
    if result:
        return result
    if sanitized_at and sanitized_at != "unknown":
        try:
            p = datetime.datetime.fromisoformat(sanitized_at.replace("Z", "+00:00"))
            if p.tzinfo is not None:
                p = p.astimezone(datetime.timezone.utc)
            return _dt_to_qdrant(p)
        except (ValueError, TypeError, AttributeError):
            pass
    return embed_now_iso

# ---------------------------------------------------------------------------
# Stable Qdrant point ID
# ---------------------------------------------------------------------------
def make_point_id(vault, doc_id, parent_index, child_index):
    key    = f"{vault}:{doc_id}:parent:{parent_index}:child:{child_index}"
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:6], "big")

# ---------------------------------------------------------------------------
# Embedding — routes to Ollama or OpenAI based on EMBEDDING_PROVIDER
# ---------------------------------------------------------------------------
def embed_text(text):
    if EMBEDDING_PROVIDER == "ollama":
        return _embed_ollama(text)
    elif EMBEDDING_PROVIDER == "openai":
        return _embed_openai(text)
    else:
        raise ValueError(f"Unknown EMBEDDING_PROVIDER: {EMBEDDING_PROVIDER}")

def _embed_ollama(text):
    data = {"model": EMBEDDING_MODEL, "input": text}
    body = json.dumps(data).encode()
    req  = urllib.request.Request(
        f"{OLLAMA_BASE}/api/embed",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT) as resp:
        result = json.loads(resp.read())
    vectors = result.get("embeddings", [])
    if not vectors or not vectors[0]:
        raise ValueError(f"Ollama returned empty embedding for model {EMBEDDING_MODEL}")
    return vectors[0]

def _embed_openai(text):
    if not OPENAI_API_KEY:
        raise ValueError("OPENAI_API_KEY not set")
    data = {"model": EMBEDDING_MODEL, "input": text}
    body = json.dumps(data).encode()
    req  = urllib.request.Request(
        "https://api.openai.com/v1/embeddings",
        data=body,
        headers={
            "Content-Type":  "application/json",
            "Authorization": f"Bearer {OPENAI_API_KEY}"
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read())
    vector = result["data"][0]["embedding"]
    if not vector:
        raise ValueError(f"OpenAI returned empty embedding for model {EMBEDDING_MODEL}")
    return vector

# ---------------------------------------------------------------------------
# Qdrant — delete existing child vectors for a parent before re-embedding
# ---------------------------------------------------------------------------
def delete_existing_vectors(parent_id):
    # Delete all child vectors for this parent using a payload filter.
    # Replaces the previous approach of generating 10,000 synthetic point IDs —
    # a filter delete targets only the real vectors in one cheap call.
    try:
        qdrant_request(
            "POST",
            f"/collections/{QDRANT_COLLECTION}/points/delete",
            {"filter": {"must": [{"key": "parent_id", "match": {"value": parent_id}}]}}
        )
        log("OK", f"Stale Qdrant vectors cleared for parent {parent_id}.", indent=2)
    except Exception as e:
        log("WARN", f"Could not clear stale vectors for {parent_id}: {e}", indent=2)

# ---------------------------------------------------------------------------
# Qdrant — upsert a single child vector
# ---------------------------------------------------------------------------
def upsert_child_vector(point_id, vector, payload):
    qdrant_request(
        "PUT",
        f"/collections/{QDRANT_COLLECTION}/points",
        {"points": [{"id": point_id, "vector": vector, "payload": payload}]}
    )

# ---------------------------------------------------------------------------
# CouchDB — mark parent embedded:true
# ---------------------------------------------------------------------------
def mark_parent_embedded(parent_doc, child_count, child_point_ids, embedded_at,
                         ctime_qdrant, mtime_qdrant):
    parent_doc["embedded"]        = True
    parent_doc["embedded_at"]     = embedded_at.isoformat()
    parent_doc["child_count"]     = child_count
    parent_doc["child_point_ids"] = child_point_ids
    parent_doc["embed_run_id"]    = RUN_ID
    # L5e: persist the SAME resolved RFC3339 datetime we wrote into the Qdrant
    # payload back onto the parent doc, so get_note (reads the parent doc) and
    # search (reads the payload) return the identical ctime/mtime. This collapses
    # the last divergence — an "unknown"/missing or legacy date-only ctime where
    # search fabricated a fallback while get_note returned the raw value.
    parent_doc["ctime"]           = ctime_qdrant
    parent_doc["mtime"]           = mtime_qdrant
    couch_request(
        "PUT",
        f"{COUCHDB_BASE}/{PIPELINE_DB}/{encode_doc_id(parent_doc['_id'])}",
        parent_doc
    )

# ---------------------------------------------------------------------------
# Warm up Ollama
# ---------------------------------------------------------------------------
def preflight_embedding(pipeline_start):
    # Validate embedding dimensions BEFORE embed_vault() deletes any vectors.
    # One warmup embed does double duty: it primes Ollama's cold start AND
    # catches a misconfigured EMBEDDING_DIMENSIONS here. Without this, the
    # dimension check only happened after delete_existing_vectors() had already
    # cleared a parent's vectors (embed.py would then exit, leaving that parent
    # with no vectors until the config is fixed and the next run re-embeds it).
    # Runs for BOTH providers — the old warmup ran for Ollama only, so a wrong
    # EMBEDDING_DIMENSIONS under OpenAI was never caught early.
    log("INFO", f"Preflight: warming up {EMBEDDING_MODEL} and validating dimensions...")
    warmup_start = now()
    try:
        vector = embed_text("warmup")
    except Exception as e:
        # Connectivity / transient failure is NOT fatal here. The first real
        # embed has full error handling and will exit cleanly if it persists —
        # we just can't validate dimensions without a vector, so skip the check.
        log("WARN", f"Preflight embed failed: {e} — skipping dimension check; "
                    f"first real embed will retry.")
        return

    if len(vector) != EMBEDDING_DIMENSIONS:
        msg = (f"Embedding dimension mismatch: configured EMBEDDING_DIMENSIONS="
               f"{EMBEDDING_DIMENSIONS}, but {EMBEDDING_PROVIDER}/{EMBEDDING_MODEL} "
               f"returned {len(vector)}. Fix EMBEDDING_DIMENSIONS before running — "
               f"aborting before any vectors are modified.")
        log("ERROR", msg)
        send_error_alert(msg, "all", "preflight dimension check", pipeline_start)
        sys.exit(1)

    warmup_duration = (now() - warmup_start).total_seconds()
    log("OK", f"{EMBEDDING_MODEL} ready, dims OK ({len(vector)}).  "
              f"warmup: {format_duration(warmup_duration)}")

# ---------------------------------------------------------------------------
# Query pipeline-state for unembedded parents
# ---------------------------------------------------------------------------
def get_unembedded_parents(vault):
    selector = {
        "type":     "parent_chunk",
        "vault":    vault,
        "embedded": False
    }
    try:
        # Paginated so a backlog of >COUCH_FIND_PAGE_SIZE unembedded parents
        # (e.g. after a full re-sanitize) is fully embedded, not truncated.
        return couch_find_all(PIPELINE_DB, selector)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"CouchDB _find failed: HTTP {e.code} — {e.reason}")

# ---------------------------------------------------------------------------
# Per-vault embed
# ---------------------------------------------------------------------------
def embed_vault(vault, pipeline_start):
    vault_start = now()
    log_separator("═")
    log("HEAD", f"Vault: {vault}")
    log_separator()

    log("INFO", "Querying pipeline-state for unembedded parents...")
    try:
        parents = get_unembedded_parents(vault)
    except Exception as e:
        log("ERROR", f"Failed to query pipeline-state: {e}")
        send_error_alert(str(e), vault, "query unembedded parents", pipeline_start)
        sys.exit(1)

    log("DATA", f"parents_found:    {len(parents)}")

    if not parents:
        log("INFO", "Nothing to embed — all parents already embedded.")
        vault_duration = (now() - vault_start).total_seconds()
        log("DATA", f"vault_time:       {format_duration(vault_duration)}")
        return 0, 0, 0

    by_doc = {}
    for p in parents:
        doc_id = p.get("doc_id", p["_id"])
        by_doc.setdefault(doc_id, []).append(p)

    log("DATA", f"notes_affected:   {len(by_doc)}")
    for doc_id, doc_parents in by_doc.items():
        sanitized_at = doc_parents[0].get("sanitized_at", "unknown")
        log("DATA",
            f"  {doc_id}  "
            f"({len(doc_parents)} parent(s))  "
            f"sanitized_at: {sanitized_at}",
            indent=2)
    print(flush=True)

    parents_embedded  = 0
    children_embedded = 0
    chars_embedded    = 0

    for parent_num, parent_doc in enumerate(parents, 1):
        parent_start  = now()
        doc_id        = parent_doc.get("doc_id", parent_doc["_id"])
        parent_id     = parent_doc["_id"]
        parent_index  = parent_doc.get("parent_index", 0)
        total_parents = parent_doc.get("total_parents", 1)
        content       = parent_doc.get("content", "")
        content_chars = parent_doc.get("content_chars", len(content))
        title         = parent_doc.get("title", "")
        ctime         = parent_doc.get("ctime", "unknown")
        mtime         = parent_doc.get("mtime", "unknown")
        sanitized_at  = parent_doc.get("sanitized_at", "unknown")
        # Optional frontmatter context written by sanitize.py (empty list if the
        # note has no topics/attendees frontmatter).
        attendees     = parent_doc.get("attendees", [])
        topics        = parent_doc.get("topics", [])

        # #16: resolve Qdrant datetimes once per parent (not per child — they
        # don't vary across children) and ALWAYS include both in the payload,
        # falling back to sanitized_at then embed-time now so a note with a
        # missing ctime/mtime stays visible to date-filtered search.
        embed_now_iso = _dt_to_qdrant(now())
        ctime_qdrant  = resolve_qdrant_datetime(ctime, sanitized_at, embed_now_iso)
        mtime_qdrant  = resolve_qdrant_datetime(mtime, sanitized_at, embed_now_iso)

        log_separator()
        log("INFO",
            f"[{parent_num}/{len(parents)}] "
            f"{doc_id}  "
            f"parent {parent_index}/{total_parents - 1}")
        log("DATA", f"parent_id:        {parent_id}")
        log("DATA", f"title:            {title}")
        log("DATA", f"content_chars:    {content_chars}")
        log("DATA", f"ctime:            {ctime}  mtime: {mtime}")
        log("DATA", f"sanitized_at:     {sanitized_at}")
        log("DATA", f"content_preview:  {content[:80].strip()!r}...")
        print(flush=True)

        if not content.strip():
            log("WARN", "Parent has no content — skipping.")
            continue

        # ── Step 1: Delete stale Qdrant vectors ─────────────────────────
        log("INFO", "Step 1: Clearing stale Qdrant vectors...")
        delete_existing_vectors(parent_id)

        # ── Step 2: Split into children ──────────────────────────────────
        log("INFO", "Step 2: Splitting into child chunks...")
        children = split_into_children(content)
        log("DATA", f"children:         {len(children)}")
        log("DATA", f"child_sizes:      {[len(c) for c in children]}")

        if not children:
            log("ERROR", "No children produced from parent content.")
            send_error_alert(
                "split_into_children returned empty list",
                vault, f"split parent {parent_id}", pipeline_start
            )
            sys.exit(1)

        # ── Step 3: Embed each child ─────────────────────────────────────
        log("INFO",
            f"Step 3: Embedding {len(children)} child(ren) "
            f"via {EMBEDDING_PROVIDER}/{EMBEDDING_MODEL}...")
        print(flush=True)

        child_point_ids = []

        for c_idx, child_content in enumerate(children):
            embedding_text = make_embedding_text(child_content, ctime, mtime, title, doc_id,
                                                 attendees=attendees, topics=topics)
            point_id       = make_point_id(vault, doc_id, parent_index, c_idx)

            log("INFO",
                f"Child {c_idx}/{len(children) - 1}  "
                f"{len(child_content)} chars  "
                f"embedding_text: {len(embedding_text)} chars  "
                f"point_id: {point_id}",
                indent=2)
            log("DATA",
                f"preview: {child_content[:60].strip()!r}...",
                indent=2)

            embed_start = now()
            try:
                # Retry transient provider failures (OpenAI 5xx/429, connection
                # blips) per EMBED_RETRY_DELAYS. On exhaustion the last exception
                # re-raises and the except branches below alert + exit exactly as
                # before — retry only DELAYS that path for a real outage.
                vector = call_with_retry(
                    lambda: embed_text(embedding_text),
                    EMBED_RETRY_DELAYS,
                    on_retry=_log_embed_retry,
                )
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                log("ERROR", f"Embedding provider unreachable: {e}")
                send_error_alert(
                    str(e), vault,
                    f"embed child {c_idx} of parent {parent_id}",
                    pipeline_start
                )
                sys.exit(1)
            except Exception as e:
                log("ERROR", f"Embedding failed: {e}")
                send_error_alert(
                    str(e), vault,
                    f"embed child {c_idx} of parent {parent_id}",
                    pipeline_start
                )
                sys.exit(1)

            embed_duration = (now() - embed_start).total_seconds()

            if len(vector) != EMBEDDING_DIMENSIONS:
                msg = (f"Vector dimension mismatch: "
                       f"expected {EMBEDDING_DIMENSIONS}, got {len(vector)}")
                log("ERROR", msg)
                send_error_alert(
                    msg, vault,
                    f"embed child {c_idx} of parent {parent_id}",
                    pipeline_start
                )
                sys.exit(1)

            # ── Step 4: Upsert to Qdrant ─────────────────────────────────
            # ctime_qdrant/mtime_qdrant resolved once per parent above (#16),
            # always present so the point is reachable by date-range filters.
            # Faceted-scoping fields derived from the doc_id path (segment 1 =
            # root, segment 2 = category). `category` is omitted entirely when
            # None so a note directly under a root simply lacks the field —
            # a category=X filter then correctly never matches it.
            root, category = derive_facets(doc_id)
            payload = {
                "doc_id":      doc_id,
                "parent_id":   parent_id,
                "vault":       vault,
                "root":        root,
                "child_index": c_idx,
                "ctime":       ctime_qdrant,
                "mtime":       mtime_qdrant,
            }
            if category is not None:
                payload["category"] = category

            upsert_start = now()
            try:
                upsert_child_vector(point_id, vector, payload)
            except Exception as e:
                log("ERROR", f"Qdrant upsert failed: {e}")
                send_error_alert(
                    str(e), vault,
                    f"upsert child {c_idx} of parent {parent_id}",
                    pipeline_start
                )
                sys.exit(1)

            upsert_duration = (now() - upsert_start).total_seconds()
            child_point_ids.append(point_id)

            log("OK",
                f"Child {c_idx} → Qdrant  "
                f"dims:{len(vector)}  "
                f"embed:{format_duration(embed_duration)}  "
                f"upsert:{format_duration(upsert_duration)}",
                indent=2)
            print(flush=True)

        # ── Step 5: Mark parent embedded:true ────────────────────────────
        log("INFO", "Step 5: Marking parent embedded:true...")
        embedded_at = now()
        try:
            mark_parent_embedded(parent_doc, len(children), child_point_ids, embedded_at,
                                 ctime_qdrant, mtime_qdrant)
        except Exception as e:
            log("ERROR", f"Failed to mark parent embedded:true: {e}")
            send_error_alert(
                str(e), vault,
                f"mark embedded:true for {parent_id}",
                pipeline_start
            )
            sys.exit(1)

        parents_embedded  += 1
        children_embedded += len(children)
        chars_embedded    += content_chars
        parent_duration    = (now() - parent_start).total_seconds()

        log("OK",
            f"Parent {parent_index} complete  "
            f"{len(children)} children  "
            f"{content_chars} chars  "
            f"{format_duration(parent_duration)}")
        log("DATA", f"point_ids:        {child_point_ids}")
        print(flush=True)

    vault_duration  = (now() - vault_start).total_seconds()
    qdrant_count    = get_qdrant_point_count()

    log_separator()
    log("HEAD", f"Vault summary: {vault}")
    log("DATA", f"parents_embedded:  {parents_embedded}")
    log("DATA", f"children_embedded: {children_embedded}")
    log("DATA", f"chars_embedded:    {chars_embedded}")
    log("DATA", f"qdrant_points:     {qdrant_count}  (collection total after run)")
    log("DATA", f"vault_time:        {format_duration(vault_duration)}")
    print(flush=True)

    return parents_embedded, children_embedded, chars_embedded

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    pipeline_start = now()

    log_separator("═", 60)
    log("HEAD", "embed.py — Child Chunking, Embedding, and Qdrant Upsert")
    log_separator("═", 60)
    log("DATA", f"run_id:              {RUN_ID}")
    log("DATA", f"vaults:              {', '.join(VAULTS)}")
    log("DATA", f"pipeline_db:         {PIPELINE_DB}")
    log("DATA", f"embedding_provider:  {EMBEDDING_PROVIDER}")
    log("DATA", f"embedding_model:     {EMBEDDING_MODEL}")
    log("DATA", f"embedding_dims:      {EMBEDDING_DIMENSIONS}")
    log("DATA", f"ollama_timeout:      {OLLAMA_TIMEOUT}s")
    log("DATA", f"qdrant:              {QDRANT_URL}  collection:{QDRANT_COLLECTION}")
    log("DATA", f"couchdb:             {COUCHDB_BASE}")
    log("DATA", f"child_size:          {CHUNK_CHILD_SIZE} chars  "
                f"overlap:{CHUNK_CHILD_OVERLAP}  "
                f"min:{CHUNK_CHILD_MIN_SIZE}")
    log("DATA", f"started:             {pipeline_start.strftime('%Y-%m-%d %H:%M:%S UTC')}")
    print(flush=True)

    qdrant_before = get_qdrant_point_count()
    log("DATA", f"qdrant_points_before: {qdrant_before}")
    print(flush=True)

    log("INFO", "Ensuring ctime/mtime payload indexes exist for date-range filtering...")
    ensure_datetime_payload_indexes()
    log("INFO", "Ensuring vault/root/category keyword indexes exist for faceted scoping...")
    ensure_keyword_payload_indexes()
    print(flush=True)

    preflight_embedding(pipeline_start)
    print(flush=True)

    total_parents  = 0
    total_children = 0
    total_chars    = 0

    for vault in VAULTS:
        parents_embedded, children_embedded, chars_embedded = embed_vault(
            vault, pipeline_start
        )
        total_parents  += parents_embedded
        total_children += children_embedded
        total_chars    += chars_embedded

    pipeline_duration = (now() - pipeline_start).total_seconds()
    qdrant_after      = get_qdrant_point_count()

    log_separator("═", 60)
    log("HEAD", "Summary")
    log_separator("═", 60)
    log("DATA", f"run_id:            {RUN_ID}")
    log("DATA", f"parents_embedded:  {total_parents}")
    log("DATA", f"children_embedded: {total_children}")
    log("DATA", f"chars_embedded:    {total_chars}")
    log("DATA", f"qdrant_before:     {qdrant_before}")
    log("DATA", f"qdrant_after:      {qdrant_after}")
    log("DATA", f"total_time:        {format_duration(pipeline_duration)}")
    log("OK",   "embed.py complete.")
    print(flush=True)

if __name__ == "__main__":
    main()
