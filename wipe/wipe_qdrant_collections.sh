#!/bin/bash
# wipe_qdrant_collections.sh
# Deletes ALL collections from Qdrant entirely.
# All vectors, payload, and indexes are permanently deleted.
#
# After running this you must:
#   1. Run bootstrap/bootstrap_qdrant.sh to recreate the collection
#   2. Reset last_embed_seq in pipeline-state to 0
#   3. Run pipeline/embed.py to re-embed all notes from scratch
#
# When running from the host (outside Docker), override QDRANT_URL:
#   QDRANT_URL=http://localhost:6333 bash wipe/wipe_qdrant_collections.sh

source "$(dirname "$0")/../bootstrap/_env.sh"
load_env "$(dirname "$0")/../.env"
QDRANT_URL="${QDRANT_URL:-http://memory-vault-qdrant:6333}"

echo "Qdrant Clean"
echo "============"
echo "Qdrant:  $QDRANT_URL"
echo ""
echo "WARNING: This will permanently delete ALL collections and vectors."
echo ""
read -p "Type 'yes' to confirm: " confirm
if [ "$confirm" != "yes" ]; then
    echo "Aborted."
    exit 1
fi
echo ""

# Get all collections
echo "Fetching collections..."
collections=$(curl -s "$QDRANT_URL/collections" | python3 -c "
import sys, json
data = json.load(sys.stdin)
for c in data.get('result', {}).get('collections', []):
    print(c['name'])
")
if [ -z "$collections" ]; then
    echo "  - No collections found, nothing to delete."
    echo ""
    echo "Done."
    exit 0
fi

echo "  Found collections:"
while IFS= read -r collection; do
    echo "    - $collection"
done <<< "$collections"
echo ""

# Delete each collection
# Private temp file via mktemp (not a predictable /tmp path), removed on exit.
# Reused across iterations — curl -o overwrites it each loop.
tmpfile=$(mktemp)
trap 'rm -f "$tmpfile"' EXIT
while IFS= read -r collection; do
    echo "Deleting: $collection..."
    response=$(curl -s -o "$tmpfile" -w "%{http_code}" \
      -X DELETE "$QDRANT_URL/collections/$collection")
    if [ "$response" == "200" ]; then
        echo "  ✓ Deleted."
    else
        echo "  ✗ ERROR: unexpected response $response"
        cat "$tmpfile"
    fi
done <<< "$collections"

echo ""
echo "Next steps:"
echo "  1. Run bootstrap/bootstrap_qdrant.sh to recreate the collection"
echo "  2. Reset last_embed_seq in pipeline-state to 0"
echo "  3. Run pipeline/embed.py to re-embed all notes from scratch"
echo ""
echo "Done."
