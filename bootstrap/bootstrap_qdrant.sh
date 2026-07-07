#!/bin/bash
# bootstrap_qdrant.sh
# Creates the memory_vault collection in Qdrant.
# Idempotent — safe to run multiple times.
#
# Collection stores embeddings for all vault notes.
# Vector size matches EMBEDDING_DIMENSIONS in .env.
# Distance metric: Cosine (standard for text embeddings).
#
# Payload indexes created for efficient filtering — matches the actual
# payload fields written by embed.py (doc_id, parent_id, vault, ctime,
# mtime, child_index). Previously indexed "path", which embed.py never
# writes — corrected here.
#   vault      — which vault the note came from
#   doc_id     — CouchDB document ID (used by cleanup.py orphan scans)
#   parent_id  — parent chunk ID in pipeline-state (used to fetch content)
#
# Run after:
#   1. Qdrant is running (docker compose up)
#   2. .env is configured with EMBEDDING_DIMENSIONS, QDRANT_URL, QDRANT_COLLECTION
#
# When running from the host (outside Docker), override QDRANT_URL:
#   QDRANT_URL=http://localhost:6333 bash bootstrap/bootstrap_qdrant.sh

set -euo pipefail

source "$(dirname "$0")/_env.sh"
load_env "$(dirname "$0")/../.env"
QDRANT_URL="${QDRANT_URL:-http://memory-vault-qdrant:6333}"
COLLECTION="${QDRANT_COLLECTION:-memory_vault}"
DIMS="${EMBEDDING_DIMENSIONS:-1536}"

echo "Qdrant Configure"
echo "================"
echo "Qdrant:      $QDRANT_URL"
echo "Collection:  $COLLECTION"
echo "Dimensions:  $DIMS"
echo ""

# Check if collection already exists
echo "Checking collection: $COLLECTION..."
response=$(curl -s -o /dev/null -w "%{http_code}" \
  "$QDRANT_URL/collections/$COLLECTION" || echo "000")
if [ "$response" == "200" ]; then
    echo "  - Already exists, skipping."
    echo ""
    echo "Done."
    exit 0
fi

# Create collection
# Private temp file via mktemp (not a predictable /tmp path), removed on exit.
tmpfile=$(mktemp)
trap 'rm -f "$tmpfile"' EXIT
echo "  Creating collection..."
response=$(curl -s -o "$tmpfile" -w "%{http_code}" \
  -X PUT "$QDRANT_URL/collections/$COLLECTION" \
  -H "Content-Type: application/json" \
  -d "{
    \"vectors\": {
      \"size\": $DIMS,
      \"distance\": \"Cosine\"
    }
  }" || echo "000")
if [ "$response" == "200" ]; then
    echo "  ✓ Collection created."
else
    echo "  ✗ ERROR: unexpected response $response — aborting." >&2
    cat "$tmpfile" >&2
    exit 1
fi

# Create payload indexes for efficient filtering
echo ""
echo "Creating payload indexes..."
for field in "vault" "doc_id" "parent_id"; do
    echo "  Indexing field: $field..."
    response=$(curl -s -o /dev/null -w "%{http_code}" \
      -X PUT "$QDRANT_URL/collections/$COLLECTION/index" \
      -H "Content-Type: application/json" \
      -d "{
        \"field_name\": \"$field\",
        \"field_schema\": \"keyword\"
      }" || echo "000")
    if [ "$response" == "200" ]; then
        echo "    ✓ Done."
    else
        echo "    ✗ ERROR: unexpected response $response — aborting." >&2
        exit 1
    fi
done

echo ""
echo "Done."
