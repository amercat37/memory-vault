#!/bin/bash
# bootstrap_all.sh
# Runs all bootstrap scripts in order. Each is idempotent — safe to
# re-run this whole script any time, individually or after a wipe.
#
# Order:
#   1. CouchDB    — single node setup, LiveSync user, vault databases,
#                   pipeline user, pipeline-state database, security,
#                   Mango index
#   2. Qdrant     — memory_vault collection + payload indexes
#   3. Ollama     — verify reachable, pull SANITIZE_MODEL and
#                   EMBEDDING_MODEL if missing
#
# Requires the root docker-compose stack already running
# (couchdb, qdrant, ollama containers up).

set -e

DIR="$(dirname "$0")"

echo "============================================================"
echo "Bootstrap: CouchDB"
echo "============================================================"
"$DIR/bootstrap_couchdb.sh"
echo ""

echo "============================================================"
echo "Bootstrap: Qdrant"
echo "============================================================"
"$DIR/bootstrap_qdrant.sh"
echo ""

echo "============================================================"
echo "Bootstrap: Ollama"
echo "============================================================"
"$DIR/bootstrap_ollama.sh"
echo ""

echo "============================================================"
echo "All bootstrap steps complete."
echo "============================================================"
