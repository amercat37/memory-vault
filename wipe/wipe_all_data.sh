#!/bin/bash
# wipe_all_data.sh
# Wipes data for CouchDB, Qdrant, and Ollama — deletes everything in
# their data directories so the next docker compose up starts fresh.
# Does NOT touch Qdrant collections in-place (see
# wipe_qdrant_collections.sh for that) — this wipes the underlying
# data directory instead, equivalent to a full reinstall.
#
# Continues attempting all three wipes even if one fails, so a problem
# with one service doesn't block wiping the others — but tracks
# failures and reports honestly at the end rather than always claiming
# success.
#
# After running this successfully:
#   1. docker compose down (if containers are running)
#   2. docker compose up -d
#   3. Run bootstrap_all.sh to recreate users, databases, and
#      collections from scratch

set -uo pipefail

DIR="$(dirname "$0")"
FAILED=()

echo "============================================================"
echo "WARNING: This will permanently delete ALL data for CouchDB,"
echo "Qdrant, and Ollama. This cannot be undone."
echo "============================================================"
echo ""
read -p "Type 'yes' to confirm: " confirm
if [ "$confirm" != "yes" ]; then
    echo "Aborted."
    exit 1
fi
echo ""

# Pass --yes to children so they skip their own prompts — confirmation
# was already collected once above. Children exit non-zero on failure
# or if --yes is not passed and stdin is not a TTY.
echo "Wiping CouchDB data..."
if ! "$DIR/wipe_couchdb_data.sh" --yes; then
    echo "  ✗ CouchDB wipe failed."
    FAILED+=("couchdb")
fi
echo ""

echo "Wiping Qdrant data..."
if ! "$DIR/wipe_qdrant_data.sh" --yes; then
    echo "  ✗ Qdrant wipe failed."
    FAILED+=("qdrant")
fi
echo ""

echo "Wiping Ollama data..."
if ! "$DIR/wipe_ollama_data.sh" --yes; then
    echo "  ✗ Ollama wipe failed."
    FAILED+=("ollama")
fi
echo ""

echo "============================================================"
if [ ${#FAILED[@]} -eq 0 ]; then
    echo "All data wiped successfully."
    echo "Next steps:"
    echo "  1. docker compose down (if running)"
    echo "  2. docker compose up -d"
    echo "  3. Run bootstrap/bootstrap_all.sh"
    echo "============================================================"
    exit 0
else
    echo "✗ COMPLETED WITH FAILURES: ${FAILED[*]}"
    echo "  Check the output above for details before proceeding."
    echo "  Data for the failed service(s) was NOT wiped."
    echo "============================================================"
    exit 1
fi
