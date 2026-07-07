#!/usr/bin/env python3
"""
reset_sanitize_seq.py
-----------------------
Forces a full re-sanitize by resetting sanitize.py's per-vault
checkpoint (pipeline:sanitize_seq:{vault}) back to "0".

sanitize.py tracks progress via CouchDB's _changes feed sequence number,
NOT a per-document flag like embed.py's embedded:true/false. Resetting
last_seq to "0" tells sanitize.py "you haven't processed anything yet"
for this vault, so its next run walks the ENTIRE changes feed from the
beginning and re-sanitizes every note — using whatever's currently in
redaction_context.md and whatever phi4-mini detects today.

This does NOT touch embed.py's embedded:true/false flags. After a full
resanitize, every parent chunk gets REPLACED with fresh content (same
doc_id, new content from the new sanitize pass) — sanitize_vault's
write_parents_to_couchdb always writes embedded:false on new/replaced
parent docs, so embed.py will naturally pick all of them up on its next
run with NO separate embed reset needed.

Run sanitize.py FIRST, then embed.py — embed.py only processes parents
that have already been sanitized, so running it before sanitize.py
finishes (or skipping sanitize.py entirely) means it finds nothing new.

Usage:
    python3 reset_sanitize_seq.py my-vault
    python3 reset_sanitize_seq.py llm-memory
    python3 reset_sanitize_seq.py my-vault llm-memory   # both at once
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
        if e.code == 404:
            raise  # 404 is handled by callers (checkpoint not found is normal)
        print(f"ERROR: CouchDB returned HTTP {e.code} for {method} {url}", file=sys.stderr)
        if e.code == 401:
            print("  Check PIPELINE_PASSWORD — authentication failed.", file=sys.stderr)
        else:
            print(f"  Response: {e.read().decode()[:200]}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as e:
        print(f"ERROR: Could not connect to CouchDB at {COUCHDB_BASE}", file=sys.stderr)
        print(f"  {e.reason}", file=sys.stderr)
        sys.exit(1)


def encode_doc_id(doc_id):
    return urllib.parse.quote(doc_id, safe="")


def reset_vault(vault):
    print(f"=== {vault} ===")
    doc_id = f"pipeline:sanitize_seq:{vault}"
    encoded = encode_doc_id(doc_id)

    try:
        existing = couch_request("GET", f"{COUCHDB_BASE}/{PIPELINE_DB}/{encoded}")
        rev = existing.get("_rev")
        # str() guard: last_seq is always written as a string by sanitize.py, but
        # an int (e.g. a hand-edited or legacy checkpoint) would TypeError on the
        # slice/len below. Coerce defensively. (#13)
        old_seq = str(existing.get("last_seq", "0"))
        print(f"  Current checkpoint: last_seq={old_seq[:50]}{'...' if len(old_seq) > 50 else ''}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print("  No existing checkpoint — nothing to reset, sanitize.py "
                  "will process from the beginning on its own next run anyway.")
            return True
        raise

    new_doc = {
        "_id":      doc_id,
        "_rev":     rev,
        "last_seq": "0",
        "last_run": existing.get("last_run", ""),
        "run_id":   existing.get("run_id", ""),
    }

    result = couch_request("PUT", f"{COUCHDB_BASE}/{PIPELINE_DB}/{encoded}", new_doc)
    if result.get("ok"):
        print(f"  Reset last_seq to '0'. sanitize.py will reprocess every "
              f"note in '{vault}' on its next run.")
        return True
    else:
        print(f"  ERROR: write did not succeed: {result}", file=sys.stderr)
        return False


def main():
    if len(sys.argv) < 2:
        print("Usage: python3 reset_sanitize_seq.py <vault> [<vault2> ...]", file=sys.stderr)
        print("Example: python3 reset_sanitize_seq.py my-vault llm-memory", file=sys.stderr)
        sys.exit(1)

    vaults = sys.argv[1:]
    all_ok = True
    for vault in vaults:
        ok = reset_vault(vault)
        all_ok = all_ok and ok

    print()
    if all_ok:
        print("Done. Run sanitize.py next, THEN embed.py (in that order).")
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
