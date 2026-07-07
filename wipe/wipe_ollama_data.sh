#!/bin/bash
# wipe_ollama_data.sh
# Wipes the Ollama model data directory.
# After running: docker compose up -d (Ollama will re-pull models on first use)
#
# When running from the host (outside Docker):
#   OLLAMA_DATA=/path/to/ollama bash wipe/wipe_ollama_data.sh

set -euo pipefail

source "$(dirname "$0")/../bootstrap/_env.sh"
load_env "$(dirname "$0")/../.env"

if [ -z "${OLLAMA_DATA:-}" ]; then
  echo "ERROR: OLLAMA_DATA not set in .env. Aborting."
  exit 1
fi

# Safety guard — reject root, relative, or paths that don't contain "ollama"
if [ "$OLLAMA_DATA" = "/" ] || [ "$OLLAMA_DATA" = "." ]; then
  echo "ERROR: OLLAMA_DATA='$OLLAMA_DATA' looks dangerous (root or relative path). Aborting."
  exit 1
fi

case "$OLLAMA_DATA" in
  *ollama*)
    ;;
  *)
    echo "ERROR: OLLAMA_DATA='$OLLAMA_DATA' does not contain 'ollama' — unexpected path. Aborting."
    exit 1
    ;;
esac

if [ ! -d "$OLLAMA_DATA" ]; then
  echo "ERROR: OLLAMA_DATA='$OLLAMA_DATA' does not exist or is not a directory. Aborting."
  exit 1
fi

echo "WARNING: This will permanently wipe all Ollama model data."
echo "  Data: $OLLAMA_DATA"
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

echo "Wiping Ollama data..."
rm -rf "${OLLAMA_DATA:?}"/{*,.[!.]*} 2>/dev/null || true
if [ -n "$(find "$OLLAMA_DATA" -mindepth 1 -print -quit)" ]; then
  echo "  ✗ ERROR: $OLLAMA_DATA not empty after wipe — insufficient permissions? (run with sudo)" >&2
  exit 1
fi
echo "  ✓ Ollama data directory wiped."
echo ""
echo "Done. Ollama will re-pull models on first use after docker compose up -d."
