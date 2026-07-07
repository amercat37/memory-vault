#!/usr/bin/env python3
"""
cleanup.py — Qdrant and pipeline-state cleanup for deleted notes
-----------------------------------------------------------------
Removes stale data left behind when notes are deleted from Obsidian.
Runs after embed.py as the final stage of the nightly pipeline:

  sanitize.py  →  embed.py  →  cleanup.py

Three cleanup modes run on every execution:

  Mode 1 — Changes feed scan
    Reads vault changes since last cleanup_seq checkpoint.
    For each deleted note (.md only):
      - Deletes child vectors from Qdrant (if parent was embedded)
      - Deletes parent docs from pipeline-state
    Saves cleanup_seq per-note after each successful cleanup.
    Catches: fresh deletions while tombstones are still in the changes feed.

  Mode 2 — Orphan scan
    Queries pipeline-state for all unique doc_ids.
    Bulk fetches those docs from the vault.
    Any doc_id that returns 404 is an orphan — its vault doc is gone
    (deleted before cleanup ran, or purged by CouchDB compaction).
    Performs the same cleanup as Mode 1.
    Catches: post-compaction ghosts that Mode 1 missed.

  Mode 3 — Qdrant straggler scan
    Scrolls all vectors from Qdrant, collects unique parent_ids.
    Bulk fetches those parent_ids from pipeline-state.
    Any parent_id that returns 404 is a straggler — its parent doc
    was deleted but its vectors were not (e.g. crash mid-cleanup).
    Deletes those orphaned vectors from Qdrant.
    Catches: vectors left behind after incomplete cleanup.

Cleanup order within each note (crash-safe):
  1. Delete from Qdrant first
  2. Delete parent docs from pipeline-state second
  3. Save checkpoint

If cleanup.py crashes between steps 1 and 2, the parent doc still
exists in pipeline-state. The next run finds it again via Mode 1 or 2,
re-attempts the Qdrant delete (no-op — already gone), then deletes
the parent. Safe to retry.

If cleanup.py crashes between steps 2 and 3, cleanup_seq is not
advanced. The next run re-processes the same note. The parent is
already gone (404) — handled gracefully.

Error handling:
  Any unrecoverable error → log ERROR + Slack alert + sys.exit(1)
  Checkpoint is not advanced past a failed note.
Fix 1: COUCHDB_BASE read from .env — was hardcoded to http://localhost:5984.
Fix 2: secret_reader.py _FILE convention — PIPELINE_PASSWORD and SLACK_WEBHOOK
       now loaded via read_secret(). Allows secrets to be mounted as files
       in Docker rather than passed as environment variables.
Fix 3: COUCHDB_BASE and QDRANT_URL defaults changed from localhost to
       Docker service names since all pipeline scripts run in the tools
       container, not on the host directly.
Fix 4: Config now loaded directly from os.environ (12-factor app style) —
       no .env file reading at runtime. Inside the container, env_file in
       docker-compose populates os.environ before startup.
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

from secret_reader import read_secret

# ---------------------------------------------------------------------------
# Config — from environment (12-factor). Inside the container, docker-compose
# env_file populates os.environ before startup. Secrets come from
# secret_reader.py which checks _FILE variants first.
# ---------------------------------------------------------------------------
COUCHDB_BASE      = os.environ.get("COUCHDB_BASE", "http://memory-vault-couchdb:5984")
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

VAULTS = [VAULT_MY, VAULT_LLM]

# Qdrant scroll batch size
QDRANT_SCROLL_LIMIT = 100

# ---------------------------------------------------------------------------
# Run ID
# ---------------------------------------------------------------------------
RUN_ID = str(uuid.uuid4())[:8]

# ---------------------------------------------------------------------------
# Logging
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
# Timing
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

def couch_request(method, url, data=None):
    body = json.dumps(data).encode() if data else None
    req  = urllib.request.Request(url, data=body, headers=couch_headers, method=method)
    with urllib.request.urlopen(req, timeout=COUCH_QDRANT_TIMEOUT) as resp:
        return json.loads(resp.read())

# Page size for paginated Mango scans. CouchDB returns a `bookmark` with every
# _find response; passing it back fetches the next page. couch_find_all loops
# until a short/empty page so the orphan scan sees EVERY parent doc — the old
# flat limit:10000 would silently skip orphans past 10k parents.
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
        if len(page) < page_size or not bookmark:
            break
    return docs

def couch_doc_exists(db, doc_id):
    try:
        couch_request("GET", f"{COUCHDB_BASE}/{db}/{encode_doc_id(doc_id)}")
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise

def couch_bulk_get(db, doc_ids):
    if not doc_ids:
        return {}
    data   = {"keys": list(doc_ids)}
    result = couch_request(
        "POST",
        f"{COUCHDB_BASE}/{db}/_all_docs?include_docs=true",
        data
    )
    found = {}
    for row in result.get("rows", []):
        if "error" in row:
            continue
        doc = row.get("doc")
        if doc and not doc.get("_deleted") and not doc.get("deleted"):
            found[row["id"]] = doc
    return found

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

def delete_qdrant_points(point_ids):
    if not point_ids:
        return
    qdrant_request(
        "POST",
        f"/collections/{QDRANT_COLLECTION}/points/delete",
        {"points": point_ids}
    )

def scroll_qdrant_all():
    points      = []
    next_offset = None

    while True:
        body = {
            "limit":        QDRANT_SCROLL_LIMIT,
            "with_payload": True,
            "with_vector":  False,
        }
        if next_offset is not None:
            body["offset"] = next_offset

        result      = qdrant_request("POST", f"/collections/{QDRANT_COLLECTION}/points/scroll", body)
        batch       = result.get("result", {}).get("points", [])
        next_offset = result.get("result", {}).get("next_page_offset")

        for point in batch:
            parent_id = point.get("payload", {}).get("parent_id")
            if parent_id:
                points.append({"id": point["id"], "parent_id": parent_id})

        if not next_offset:
            break

    return points

# ---------------------------------------------------------------------------
# Slack alert
# ---------------------------------------------------------------------------
def send_error_alert(error_msg, vault, step, pipeline_start):
    duration = format_duration((now() - pipeline_start).total_seconds())
    message  = (
        f"✗ cleanup.py failed\n"
        f"  vault:    {vault}\n"
        f"  step:     {step}\n"
        f"  error:    {error_msg}\n"
        f"  run_id:   {RUN_ID}\n"
        f"  elapsed:  {duration}\n"
        f"  action:   fix error and rerun — stale data may remain"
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
# Checkpoint helpers
# ---------------------------------------------------------------------------
def cleanup_seq_doc_id(vault):
    return f"pipeline:cleanup_seq:{vault}"

def get_last_seq(vault):
    doc_id = cleanup_seq_doc_id(vault)
    try:
        doc = couch_request("GET", f"{COUCHDB_BASE}/{PIPELINE_DB}/{encode_doc_id(doc_id)}")
        return doc.get("last_seq", "0"), doc.get("_rev")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "0", None
        raise

def save_seq_checkpoint(vault, seq, pipeline_start, rev=None):
    doc_id = cleanup_seq_doc_id(vault)
    doc    = {
        "_id":      doc_id,
        "last_seq": seq,
        "last_run": pipeline_start.isoformat(),
        "run_id":   RUN_ID,
    }
    if rev:
        doc["_rev"] = rev
    result = couch_request("PUT", f"{COUCHDB_BASE}/{PIPELINE_DB}/{encode_doc_id(doc_id)}", doc)
    return result.get("rev")

# ---------------------------------------------------------------------------
# Core cleanup — delete parents and their Qdrant vectors for a doc_id
# ---------------------------------------------------------------------------
def cleanup_doc(doc_id, vault, pipeline_start, source=""):
    query = {
        "selector": {
            "type":   "parent_chunk",
            "doc_id": doc_id,
        },
        "limit": 1000
    }
    try:
        result  = couch_request("POST", f"{COUCHDB_BASE}/{PIPELINE_DB}/_find", query)
        parents = result.get("docs", [])
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"CouchDB _find failed for {doc_id}: HTTP {e.code}")

    if not parents:
        log("SKIP", f"No parents found for {doc_id} — nothing to clean up.", indent=2)
        return 0, 0

    log("DATA", f"Found {len(parents)} parent(s) for {doc_id}  [{source}]", indent=2)

    parents_deleted = 0
    vectors_deleted = 0

    for parent in parents:
        parent_id = parent["_id"]
        embedded  = parent.get("embedded", False)

        if embedded:
            point_ids = parent.get("child_point_ids", [])
            if point_ids:
                try:
                    delete_qdrant_points(point_ids)
                    vectors_deleted += len(point_ids)
                    log("OK", f"Qdrant: deleted {len(point_ids)} vector(s) for {parent_id}", indent=2)
                except Exception as e:
                    raise RuntimeError(f"Qdrant delete failed for {parent_id}: {e}")
            else:
                log("WARN", f"embedded:true but no child_point_ids on {parent_id}", indent=2)
        else:
            log("SKIP", f"Parent {parent_id} not embedded — no Qdrant vectors to delete", indent=2)

        try:
            couch_request(
                "DELETE",
                f"{COUCHDB_BASE}/{PIPELINE_DB}/{encode_doc_id(parent_id)}?rev={parent['_rev']}"
            )
            parents_deleted += 1
            log("OK", f"pipeline-state: deleted {parent_id}", indent=2)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                log("SKIP", f"Parent {parent_id} already deleted", indent=2)
                parents_deleted += 1
            else:
                raise RuntimeError(f"CouchDB delete failed for {parent_id}: HTTP {e.code}")

    return parents_deleted, vectors_deleted

# ---------------------------------------------------------------------------
# Mode 1 — Changes feed scan
# ---------------------------------------------------------------------------
def mode1_changes_scan(vault, pipeline_start):
    log_separator()
    log("HEAD", f"Mode 1 — Changes feed scan: {vault}")

    last_seq, seq_rev = get_last_seq(vault)
    log("DATA", f"last_seq: {str(last_seq)[:60]}")

    changes_url = (f"{COUCHDB_BASE}/{vault}/_changes"
                   f"?since={last_seq}&include_docs=true")
    try:
        changes      = couch_request("GET", changes_url)
        results      = changes.get("results", [])
        new_last_seq = changes.get("last_seq", last_seq)
    except Exception as e:
        log("ERROR", f"CouchDB unreachable fetching changes for {vault}: {e}")
        send_error_alert(str(e), vault, "changes feed", pipeline_start)
        sys.exit(1)

    deleted_docs = [
        change for change in results
        if "doc" in change
        and (change["doc"].get("deleted") or change["doc"].get("_deleted"))
        and change["doc"].get("path", change["doc"].get("_id", "")).endswith(".md")
    ]

    log("DATA", f"Total changes:    {len(results)}")
    log("DATA", f"Deleted .md docs: {len(deleted_docs)}")

    if not deleted_docs:
        log("INFO", "Nothing to clean up.")
        try:
            seq_rev = save_seq_checkpoint(vault, new_last_seq, pipeline_start, seq_rev)
            log("OK", f"Sequence updated: {str(new_last_seq)[:60]}")
        except Exception as e:
            log("ERROR", f"Failed to save checkpoint: {e}")
            send_error_alert(str(e), vault, "save checkpoint", pipeline_start)
            sys.exit(1)
        return 0, 0, 0

    notes_cleaned   = 0
    parents_deleted = 0
    vectors_deleted = 0

    for change in deleted_docs:
        doc    = change["doc"]
        doc_id = doc["_id"]
        path   = doc.get("path", doc_id)
        seq    = change.get("seq", new_last_seq)

        log_separator()
        log("INFO", f"Deleted note: {path}")
        log("DATA", f"doc_id: {doc_id}", indent=2)

        try:
            p, v = cleanup_doc(doc_id, vault, pipeline_start, source="mode1")
            parents_deleted += p
            vectors_deleted += v
        except Exception as e:
            log("ERROR", f"Cleanup failed for {doc_id}: {e}")
            send_error_alert(str(e), vault, f"cleanup {doc_id}", pipeline_start)
            sys.exit(1)

        try:
            seq_rev = save_seq_checkpoint(vault, seq, pipeline_start, seq_rev)
            log("OK", f"Checkpointed: {str(seq)[:60]}")
        except Exception as e:
            log("ERROR", f"Failed to save checkpoint: {e}")
            send_error_alert(str(e), vault, "save checkpoint", pipeline_start)
            sys.exit(1)

        notes_cleaned += 1
        log("OK", f"Cleaned: {path}  parents:{p}  vectors:{v}")

    try:
        seq_rev = save_seq_checkpoint(vault, new_last_seq, pipeline_start, seq_rev)
        log("OK", f"Sequence advanced: {str(new_last_seq)[:60]}")
    except Exception as e:
        log("ERROR", f"Failed to save final checkpoint: {e}")
        send_error_alert(str(e), vault, "save final checkpoint", pipeline_start)
        sys.exit(1)

    return notes_cleaned, parents_deleted, vectors_deleted

# ---------------------------------------------------------------------------
# Mode 2 — Orphan scan
# ---------------------------------------------------------------------------
def mode2_orphan_scan(vault, pipeline_start):
    log_separator()
    log("HEAD", f"Mode 2 — Orphan scan: {vault}")

    selector = {
        "type":  "parent_chunk",
        "vault": vault,
    }
    try:
        # Paginated: the orphan scan MUST see every parent doc, or it would
        # leave orphaned Qdrant vectors behind for any parent past the cap.
        parents = couch_find_all(PIPELINE_DB, selector, fields=["doc_id"])
    except urllib.error.HTTPError as e:
        log("ERROR", f"CouchDB _find failed: HTTP {e.code}")
        send_error_alert(f"_find failed: HTTP {e.code}", vault, "mode2 _find", pipeline_start)
        sys.exit(1)

    unique_doc_ids = list(set(p["doc_id"] for p in parents))
    log("DATA", f"Unique doc_ids in pipeline-state: {len(unique_doc_ids)}")

    if not unique_doc_ids:
        log("INFO", "No parents in pipeline-state — nothing to scan.")
        return 0, 0, 0

    try:
        existing = couch_bulk_get(vault, unique_doc_ids)
    except Exception as e:
        log("ERROR", f"Bulk fetch from vault failed: {e}")
        send_error_alert(str(e), vault, "mode2 bulk fetch", pipeline_start)
        sys.exit(1)

    orphan_ids = [did for did in unique_doc_ids if did not in existing]
    log("DATA", f"Vault docs found:  {len(existing)}")
    log("DATA", f"Orphaned doc_ids:  {len(orphan_ids)}")

    if not orphan_ids:
        log("INFO", "No orphans found.")
        return 0, 0, 0

    orphans_found   = 0
    parents_deleted = 0
    vectors_deleted = 0

    for doc_id in orphan_ids:
        log_separator()
        log("INFO", f"Orphan: {doc_id}")

        try:
            p, v = cleanup_doc(doc_id, vault, pipeline_start, source="mode2")
            parents_deleted += p
            vectors_deleted += v
            orphans_found   += 1
            log("OK", f"Cleaned orphan: {doc_id}  parents:{p}  vectors:{v}")
        except Exception as e:
            log("ERROR", f"Cleanup failed for orphan {doc_id}: {e}")
            send_error_alert(str(e), vault, f"mode2 cleanup {doc_id}", pipeline_start)
            sys.exit(1)

    return orphans_found, parents_deleted, vectors_deleted

# ---------------------------------------------------------------------------
# Mode 3 — Qdrant straggler scan
# ---------------------------------------------------------------------------
def mode3_qdrant_scan(pipeline_start):
    log_separator()
    log("HEAD", "Mode 3 — Qdrant straggler scan")

    try:
        points = scroll_qdrant_all()
    except Exception as e:
        log("ERROR", f"Qdrant scroll failed: {e}")
        send_error_alert(str(e), "qdrant", "mode3 scroll", pipeline_start)
        sys.exit(1)

    log("DATA", f"Total vectors in Qdrant: {len(points)}")

    if not points:
        log("INFO", "Qdrant collection is empty — nothing to scan.")
        return 0

    unique_parent_ids = list(set(p["parent_id"] for p in points))
    log("DATA", f"Unique parent_ids: {len(unique_parent_ids)}")

    try:
        existing = couch_bulk_get(PIPELINE_DB, unique_parent_ids)
    except Exception as e:
        log("ERROR", f"Bulk fetch from pipeline-state failed: {e}")
        send_error_alert(str(e), "pipeline-state", "mode3 bulk fetch", pipeline_start)
        sys.exit(1)

    straggler_point_ids = [
        p["id"] for p in points
        if p["parent_id"] not in existing
    ]

    log("DATA", f"Straggler vectors: {len(straggler_point_ids)}")

    if not straggler_point_ids:
        log("INFO", "No straggler vectors found.")
        return 0

    log("INFO", f"Deleting {len(straggler_point_ids)} straggler vector(s) from Qdrant...")
    try:
        delete_qdrant_points(straggler_point_ids)
        log("OK", f"Deleted {len(straggler_point_ids)} straggler vector(s).")
    except Exception as e:
        log("ERROR", f"Qdrant straggler delete failed: {e}")
        send_error_alert(str(e), "qdrant", "mode3 straggler delete", pipeline_start)
        sys.exit(1)

    return len(straggler_point_ids)

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    pipeline_start = now()

    log_separator("═", 60)
    log("HEAD", "cleanup.py — Stale Data Cleanup")
    log_separator("═", 60)
    log("DATA", f"run_id:       {RUN_ID}")
    log("DATA", f"vaults:       {', '.join(VAULTS)}")
    log("DATA", f"pipeline_db:  {PIPELINE_DB}")
    log("DATA", f"qdrant:       {QDRANT_URL}  collection:{QDRANT_COLLECTION}")
    log("DATA", f"couchdb:      {COUCHDB_BASE}")
    log("DATA", f"started:      {pipeline_start.strftime('%Y-%m-%d %H:%M:%S UTC')}")
    print(flush=True)

    qdrant_before = get_qdrant_point_count()
    log("DATA", f"qdrant_points_before: {qdrant_before}")
    print(flush=True)

    total_notes_cleaned   = 0
    total_orphans_found   = 0
    total_parents_deleted = 0
    total_vectors_deleted = 0

    for vault in VAULTS:
        log_separator("═")
        log("HEAD", f"Vault: {vault}")
        log_separator("═")

        n, p, v = mode1_changes_scan(vault, pipeline_start)
        total_notes_cleaned   += n
        total_parents_deleted += p
        total_vectors_deleted += v
        log("DATA", f"Mode 1: notes_cleaned:{n}  parents:{p}  vectors:{v}")
        print(flush=True)

        o, p, v = mode2_orphan_scan(vault, pipeline_start)
        total_orphans_found   += o
        total_parents_deleted += p
        total_vectors_deleted += v
        log("DATA", f"Mode 2: orphans_found:{o}  parents:{p}  vectors:{v}")
        print(flush=True)

    v = mode3_qdrant_scan(pipeline_start)
    total_vectors_deleted += v
    log("DATA", f"Mode 3: straggler_vectors:{v}")
    print(flush=True)

    pipeline_duration = (now() - pipeline_start).total_seconds()
    qdrant_after      = get_qdrant_point_count()

    log_separator("═", 60)
    log("HEAD", "Summary")
    log_separator("═", 60)
    log("DATA", f"run_id:                {RUN_ID}")
    log("DATA", f"notes_cleaned:         {total_notes_cleaned}  (mode 1)")
    log("DATA", f"orphans_cleaned:       {total_orphans_found}  (mode 2)")
    log("DATA", f"straggler_vectors:     {v}  (mode 3)")
    log("DATA", f"total_parents_deleted: {total_parents_deleted}")
    log("DATA", f"total_vectors_deleted: {total_vectors_deleted}")
    log("DATA", f"qdrant_before:         {qdrant_before}")
    log("DATA", f"qdrant_after:          {qdrant_after}")
    log("DATA", f"total_time:            {format_duration(pipeline_duration)}")
    log("OK",   "cleanup.py complete.")
    print(flush=True)

if __name__ == "__main__":
    main()
