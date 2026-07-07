#!/bin/bash
# wipe_qdrant_data.sh
# Wipes the Qdrant vector storage directory.
# After running:
#   1. docker compose up -d
#   2. bash bootstrap/bootstrap_qdrant.sh  (recreates the collection)
#   3. python3 pipeline/embed.py           (re-embeds all notes)
#
# When running from the host (outside Docker):
#   QDRANT_DATA=/path/to/qdrant bash wipe/wipe_qdrant_data.sh

set -euo pipefail

source "$(dirname "$0")/../bootstrap/_env.sh"
load_env "$(dirname "$0")/../.env"

if [ -z "${QDRANT_DATA:-}" ]; then
  echo "ERROR: QDRANT_DATA not set in .env. Aborting."
  exit 1
fi

# Safety guard — reject root, relative, or paths that don't contain "qdrant"
if [ "$QDRANT_DATA" = "/" ] || [ "$QDRANT_DATA" = "." ]; then
  echo "ERROR: QDRANT_DATA='$QDRANT_DATA' looks dangerous (root or relative path). Aborting."
  exit 1
fi

case "$QDRANT_DATA" in
  *qdrant*)
    ;;
  *)
    echo "ERROR: QDRANT_DATA='$QDRANT_DATA' does not contain 'qdrant' — unexpected path. Aborting."
    exit 1
    ;;
esac

if [ ! -d "$QDRANT_DATA" ]; then
  echo "ERROR: QDRANT_DATA='$QDRANT_DATA' does not exist or is not a directory. Aborting."
  exit 1
fi

echo "WARNING: This will permanently wipe all Qdrant vector data."
echo "  Data: $QDRANT_DATA"
echo ""
if [ "${1:-}" = "--yes" ]; then
  confirm="yes"
else
  read -p "Type 'yes' to confirm: " confirm
fi
if [ "$confirm" != "yes" ]; then
  echo "Aborted."
  exit 1
fi
echo ""

echo "Wiping Qdrant data..."
rm -rf "${QDRANT_DATA:?}"/{*,.[!.]*} 2>/dev/null || true
if [ -n "$(find "$QDRANT_DATA" -mindepth 1 -print -quit)" ]; then
  echo "  ✗ ERROR: $QDRANT_DATA not empty after wipe — insufficient permissions? (run with sudo)" >&2
  exit 1
fi
echo "  ✓ Qdrant data directory wiped."
echo ""
echo "Done. Next steps:"
echo "  1. docker compose up -d"
echo "  2. bash bootstrap/bootstrap_qdrant.sh"
echo "  3. python3 pipeline/embed.py"
