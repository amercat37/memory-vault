#!/usr/bin/env bash
#
# wipe_couchdb_embedded.sh
# -------------------------
# Full embedding reset: resets embedded:false on ALL parent chunks for
# VAULT_MY and VAULT_LLM in PIPELINE_DB, then deletes the Qdrant
# collection so it can be recreated at a new vector dimension.
#
# Use this when switching embedding models. After running:
#   1. Update EMBEDDING_MODEL / EMBEDDING_DIMENSIONS / EMBEDDING_PROVIDER in .env
#   2. Run bootstrap/bootstrap_qdrant.sh to recreate the collection
#   3. Run pipeline/embed.py — it will re-embed everything from scratch
#
# Does NOT touch sanitize.py's checkpoint — nothing gets resanitized.
# Does NOT touch vault metadata docs — only PIPELINE_DB parent chunks.
#
# When running from the host (outside Docker), override URLs:
#   COUCHDB_BASE=http://localhost:5984 QDRANT_URL=http://localhost:6333 \
#   bash wipe/wipe_couchdb_embedded_flag.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$SCRIPT_DIR/../.env"

source "$SCRIPT_DIR/../bootstrap/_env.sh"
load_env "$ENV_FILE"

# read_secret() is provided by _env.sh (sourced above): env var -> ${NAME}_FILE
# -> $SECRETS_DIR/<basename> host fallback.

PIPELINE_PASSWORD="$(read_secret PIPELINE_PASSWORD)"

COUCHDB_URL="${COUCHDB_BASE:-http://memory-vault-couchdb:5984}"
QDRANT_URL="${QDRANT_URL:-http://memory-vault-qdrant:6333}"
DB="${PIPELINE_DB:?PIPELINE_DB not set in .env}"
PIPELINE_USER="${PIPELINE_USER:?PIPELINE_USER not set in .env}"
VAULT_MY="${VAULT_MY:?VAULT_MY not set in .env}"
VAULT_LLM="${VAULT_LLM:?VAULT_LLM not set in .env}"
QDRANT_COLLECTION="${QDRANT_COLLECTION:-memory_vault}"

echo "CouchDB:    $COUCHDB_URL"
echo "Qdrant:     $QDRANT_URL"
echo "Collection: $QDRANT_COLLECTION"
echo "Vaults:     $VAULT_MY, $VAULT_LLM"
echo "DB:         $DB"
echo

echo "This will:"
echo "  1. Reset embedded:false on ALL parent chunks in '$VAULT_MY'"
echo "  2. Reset embedded:false on ALL parent chunks in '$VAULT_LLM'"
echo "  3. Delete the Qdrant collection '$QDRANT_COLLECTION'"
echo
echo "After this: update .env, run bootstrap_qdrant.sh, then run embed.py"
echo
read -r -p "Type 'yes' to proceed: " confirm
if [[ "$confirm" != "yes" ]]; then
    echo "Aborted — nothing was changed."
    exit 1
fi
echo

# ---------------------------------------------------------------------------
# Paginated Mango _find (L2). Follows CouchDB's bookmark until a short/empty page
# so a vault with more than one page of parents is never silently truncated — the
# old flat limit:100000 would drop docs past 100k. Echoes a single {"docs":[...]}
# blob combining all pages (same shape the caller already parses). Returns
# non-zero and echoes the error blob if any page _find fails. Mirrors the
# bookmark-paging in pipeline/embed.py's couch_find_all.
# ---------------------------------------------------------------------------
COUCH_FIND_PAGE_SIZE="${COUCH_FIND_PAGE_SIZE:-2000}"
couch_find_all() {
    local vault="$1"
    local bookmark=""
    local tmp; tmp="$(mktemp)"          # JSONL accumulator: one doc per line
    : > "$tmp"
    while :; do
        # $vault/bookmark via argv (not interpolated) — a quote/backslash in the
        # name would otherwise break the Python literal (SyntaxError, #12).
        local query_body
        query_body=$(python3 -c "
import json, sys
q = {'selector': {'type': 'parent_chunk', 'vault': sys.argv[1]}, 'limit': int(sys.argv[2])}
if sys.argv[3]:
    q['bookmark'] = sys.argv[3]
print(json.dumps(q))
" "$vault" "$COUCH_FIND_PAGE_SIZE" "$bookmark")

        local resp
        resp="$(curl -s -u "${PIPELINE_USER}:${PIPELINE_PASSWORD}" \
            -X POST "${COUCHDB_URL}/${DB}/_find" \
            -H "Content-Type: application/json" \
            -d "$query_body")"

        # Append this page's docs (JSONL) and report bookmark + page length.
        # A non-zero exit from python signals an error blob — abort the scan.
        local bm_len
        if ! bm_len="$(echo "$resp" | python3 -c "
import sys, json
resp = json.load(sys.stdin)
if 'error' in resp:
    sys.exit(2)
page = resp.get('docs', [])
with open(sys.argv[1], 'a') as f:
    for d in page:
        f.write(json.dumps(d) + '\n')
print(resp.get('bookmark') or '')
print(len(page))
" "$tmp")"; then
            rm -f "$tmp"
            echo "$resp"
            return 1
        fi

        bookmark="$(echo "$bm_len" | sed -n '1p')"
        local page_len; page_len="$(echo "$bm_len" | sed -n '2p')"
        if [ "$page_len" -lt "$COUCH_FIND_PAGE_SIZE" ] || [ -z "$bookmark" ]; then
            break
        fi
    done
    python3 -c "
import sys, json
docs = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
print(json.dumps({'docs': docs}))
" "$tmp"
    rm -f "$tmp"
    return 0
}

# ---------------------------------------------------------------------------
# Reset embedded:false for a single vault
# ---------------------------------------------------------------------------
reset_vault() {
    local vault="$1"
    echo "=== Resetting $vault ==="

    if ! find_result="$(couch_find_all "$vault")"; then
        echo "ERROR: _find query failed for $vault:" >&2
        echo "$find_result" >&2
        exit 1
    fi

    total_count="$(echo "$find_result" | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(len(d.get('docs', [])))
")"

    echo "Found $total_count parent chunk(s) for '$vault'."

    if [[ "$total_count" -eq 0 ]]; then
        echo "Nothing to reset."
        echo
        return
    fi

    reset_count=0
    fail_count=0

    while IFS= read -r doc_json; do
        doc_id="$(echo "$doc_json" | python3 -c "import sys,json; print(json.load(sys.stdin)['_id'])")"
        encoded_id="$(python3 -c "import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=''))" "$doc_id")"

        updated_doc="$(echo "$doc_json" | python3 -c "
import sys, json
doc = json.load(sys.stdin)
doc['embedded'] = False
doc.pop('embedded_at', None)
doc.pop('child_count', None)
doc.pop('child_point_ids', None)
doc.pop('embed_run_id', None)
print(json.dumps(doc))
")"

        result="$(echo "$updated_doc" | curl -s -u "${PIPELINE_USER}:${PIPELINE_PASSWORD}" \
            -X PUT "${COUCHDB_URL}/${DB}/${encoded_id}" \
            -H "Content-Type: application/json" \
            -d @-)"

        ok="$(echo "$result" | python3 -c "import sys,json; print(json.load(sys.stdin).get('ok', False))" 2>/dev/null || echo "False")"

        if [[ "$ok" == "True" ]]; then
            reset_count=$((reset_count + 1))
        else
            echo "  FAILED: $doc_id — $result" >&2
            fail_count=$((fail_count + 1))
        fi
    done < <(echo "$find_result" | python3 -c "
import sys, json
d = json.load(sys.stdin)
for doc in d.get('docs', []):
    print(json.dumps(doc))
")

    echo "Reset $reset_count of $total_count parent chunk(s)."
    if [[ "$fail_count" -gt 0 ]]; then
        echo "WARNING: $fail_count failed — see errors above." >&2
    fi
    echo
}

# ---------------------------------------------------------------------------
# Step 1 + 2: Reset both vaults
# ---------------------------------------------------------------------------
reset_vault "$VAULT_MY"
reset_vault "$VAULT_LLM"

# ---------------------------------------------------------------------------
# Step 3: Delete Qdrant collection
# ---------------------------------------------------------------------------
echo "=== Deleting Qdrant collection: $QDRANT_COLLECTION ==="
result="$(curl -s -o /dev/null -w "%{http_code}" -X DELETE \
    "${QDRANT_URL}/collections/${QDRANT_COLLECTION}")"

if [[ "$result" == "200" ]]; then
    echo "Collection deleted."
elif [[ "$result" == "404" ]]; then
    echo "Collection not found — already deleted or never created."
else
    echo "WARNING: unexpected response $result from Qdrant." >&2
fi
echo

echo "Done. Next steps:"
echo "  1. Update EMBEDDING_MODEL / EMBEDDING_DIMENSIONS / EMBEDDING_PROVIDER in .env"
echo "  2. Run bootstrap/bootstrap_qdrant.sh to recreate the collection"
echo "  3. Run pipeline/embed.py"
