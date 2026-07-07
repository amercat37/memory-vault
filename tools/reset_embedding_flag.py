#!/usr/bin/env python3
"""
reset_embedded_flag.py
-----------------------
Forces a full re-embed by setting embedded:false on every existing
parent_chunk document in pipeline-state, for one or both vaults.
Does NOT touch sanitize.py's checkpoint, redacted_content, or any vault
note — only flips the "has embed.py processed this parent yet" flag back
to false, so embed.py's get_unembedded_parents() picks every parent back
up on its next run.
Use this after any embed.py change that needs to apply retroactively to
already-embedded content (e.g. the ctime/mtime datetime-format change —
existing Qdrant points have the OLD plain-date format and won't be
date-range-filterable until re-embedded with the new format).
Usage:
    python3 reset_embedding_flag.py my-vault
    python3 reset_embedding_flag.py llm-memory
    python3 reset_embedding_flag.py my-vault llm-memory   # both at once
"""
import sys
import os
import json
import base64
import urllib.request
import urllib.error
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../pipeline"))
from secret_reader import read_secret

# ---------------------------------------------------------------------------
# Config — from environment (12-factor). Inside the container, docker-compose
# env_file populates os.environ before startup. Secrets come from
# secret_reader.py which checks _FILE variants first.
# ---------------------------------------------------------------------------
COUCHDB_BASE      = os.environ.get("COUCHDB_BASE", "http://memory-vault-couchdb:5984")
PIPELINE_DB       = os.environ["PIPELINE_DB"]
PIPELINE_USER     = os.environ["PIPELINE_USER"]
PIPELINE_PASSWORD = read_secret("PIPELINE_PASSWORD")

credentials = base64.b64encode(f"{PIPELINE_USER}:{PIPELINE_PASSWORD}".encode()).decode()
headers = {"Authorization": f"Basic {credentials}", "Content-Type": "application/json"}

def couch_request(method, url, data=None):
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        print(f"ERROR: CouchDB returned HTTP {e.code} for {method} {url}", file=sys.stderr)
        if e.code == 401:
            print("  Check PIPELINE_PASSWORD — authentication failed.", file=sys.stderr)
        elif e.code == 404:
            print("  Database or document not found.", file=sys.stderr)
        else:
            print(f"  Response: {e.read().decode()[:200]}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as e:
        print(f"ERROR: Could not connect to CouchDB at {COUCHDB_BASE}", file=sys.stderr)
        print(f"  {e.reason}", file=sys.stderr)
        sys.exit(1)

# Page size for paginated Mango scans. CouchDB returns a `bookmark` with every
# _find response; passing it back fetches the next page. couch_find_all loops
# until a short/empty page so a result set larger than one page is never silently
# truncated — the old flat limit:10000 here (L2) would drop parents past 10k.
# Mirrors pipeline/embed.py's couch_find_all (kept local: importing embed.py would
# pull in its full Qdrant/OpenAI config at module load).
COUCH_FIND_PAGE_SIZE = int(os.environ.get("COUCH_FIND_PAGE_SIZE", 2000))

def couch_find_all(db, selector, fields=None, page_size=COUCH_FIND_PAGE_SIZE):
    docs = []
    bookmark = None
    while True:
        query = {"selector": selector, "limit": page_size}
        if fields is not None:
            query["fields"] = fields
        if bookmark is not None:
            query["bookmark"] = bookmark
        result = couch_request("POST", f"{COUCHDB_BASE}/{db}/_find", query)
        page = result.get("docs", [])
        docs.extend(page)
        bookmark = result.get("bookmark")
        # A page shorter than page_size is the last one. CouchDB still returns a
        # bookmark there, so also stop if it ever omits one (defensive).
        if len(page) < page_size or not bookmark:
            break
    return docs

def reset_vault(vault):
    print(f"=== {vault} ===")
    docs = couch_find_all(
        PIPELINE_DB, {"type": "parent_chunk", "vault": vault, "embedded": True})
    print(f"  Found {len(docs)} already-embedded parent(s) to reset.")
    if not docs:
        print("  Nothing to do.")
        return 0, 0
    for doc in docs:
        doc["embedded"] = False
    bulk_result = couch_request(
        "POST", f"{COUCHDB_BASE}/{PIPELINE_DB}/_bulk_docs", {"docs": docs}
    )
    # _bulk_docs returns a LIST of per-doc results on success. A whole-request
    # failure can instead return a dict (e.g. {"error":...,"reason":...}); the
    # old `for r in bulk_result` would then iterate dict KEYS (strings) and
    # crash with AttributeError on r.get(). Fail clearly instead.
    if not isinstance(bulk_result, list):
        print(f"  ERROR: _bulk_docs did not return a list (whole-request error?).",
              file=sys.stderr)
        print(f"  Response: {bulk_result}", file=sys.stderr)
        sys.exit(1)
    succeeded = sum(1 for r in bulk_result if r.get("ok"))
    failed = [r for r in bulk_result if not r.get("ok")]
    print(f"  Reset: {succeeded}/{len(docs)} succeeded.")
    if failed:
        print(f"  WARNING: {len(failed)} failed (e.g. _rev conflict). Details:")
        for f in failed[:5]:
            print(f"    {f}")
        if len(failed) > 5:
            print(f"    ... and {len(failed) - 5} more.")
    return succeeded, len(failed)

def main():
    if len(sys.argv) < 2:
        print("Usage: python3 reset_embedding_flag.py <vault> [<vault2> ...]", file=sys.stderr)
        print("Example: python3 reset_embedding_flag.py my-vault llm-memory", file=sys.stderr)
        sys.exit(1)
    vaults = sys.argv[1:]
    total_ok = 0
    total_fail = 0
    for vault in vaults:
        ok, fail = reset_vault(vault)
        total_ok += ok
        total_fail += fail
    print()
    print(f"Total reset: {total_ok} parent(s), {total_fail} failure(s).")
    if total_fail == 0:
        print("Next embed.py run will re-embed everything reset above.")
    sys.exit(0 if total_fail == 0 else 1)

if __name__ == "__main__":
    main()
