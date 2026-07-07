#!/bin/bash
set -euo pipefail

source "$(dirname "$0")/_env.sh"
load_env "$(dirname "$0")/../.env"

# Ollama runs permanently via the root docker-compose.yaml alongside
# CouchDB and Qdrant — this script no longer starts or stops it.
# Just verify it's reachable, then pull any models that are missing.
#
# When running from the host (outside Docker), override OLLAMA_BASE:
#   OLLAMA_BASE=http://localhost:11434 bash bootstrap/bootstrap_ollama.sh

OLLAMA_BASE="${OLLAMA_BASE:-http://memory-vault-ollama:11434}"

echo "Checking Ollama..."
if ! curl -sf "$OLLAMA_BASE/api/tags" > /dev/null; then
  echo "  ✗ Ollama not reachable at $OLLAMA_BASE." >&2
  echo "  Make sure the root docker-compose stack is running." >&2
  exit 1
fi
echo "  ✓ Ollama is up."
echo ""

# Use exact JSON match to avoid substring false positives
# e.g. "phi4-mini" must not match "phi4-mini-instruct"
is_model_available() {
  local model="$1"
  curl -sf "$OLLAMA_BASE/api/tags" | \
    python3 -c "
import json, sys
data = json.load(sys.stdin)
models = [m['name'] for m in data.get('models', [])]
target = sys.argv[1]
# Match exact name or exact name:latest
available = any(m == target or m == target + ':latest' or m.split(':')[0] == target for m in models)
sys.exit(0 if available else 1)
" "$model"
}

# Check if SANITIZE_MODEL is already pulled
echo "Checking for $SANITIZE_MODEL..."
if is_model_available "$SANITIZE_MODEL"; then
  echo "  - Already exists, skipping."
else
  echo "  Pulling $SANITIZE_MODEL..."
  curl -sf -X POST "$OLLAMA_BASE/api/pull" \
    -H "Content-Type: application/json" \
    -d "{\"name\": \"$SANITIZE_MODEL\"}"
  echo "  ✓ Done."
fi
echo ""

# Pull embedding model if provider is ollama
if [ "$EMBEDDING_PROVIDER" = "ollama" ]; then
  echo "Checking for $EMBEDDING_MODEL..."
  if is_model_available "$EMBEDDING_MODEL"; then
    echo "  - Already exists, skipping."
  else
    echo "  Pulling $EMBEDDING_MODEL..."
    curl -sf -X POST "$OLLAMA_BASE/api/pull" \
      -H "Content-Type: application/json" \
      -d "{\"name\": \"$EMBEDDING_MODEL\"}"
    echo "  ✓ Done."
  fi
  echo ""
fi

echo "Done."
