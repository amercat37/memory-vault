#!/bin/bash
# bootstrap_couchdb.sh
# Idempotent — safe to run multiple times.
#
# Configures CouchDB via API — creates users, databases, security,
# and Mango indexes. Requires CouchDB to be running.
#
# Run generate_couchdb_ini.sh BEFORE docker compose up on a fresh
# deployment to ensure docker.ini and livesync.ini exist before
# CouchDB starts.
#
# Usage:
#   bash bootstrap/generate_couchdb_ini.sh   # before docker compose up
#   docker compose up -d
#   bash bootstrap/bootstrap_couchdb.sh      # after CouchDB is running
#
# When running from the host (outside Docker), override COUCHDB_BASE:
#   COUCHDB_BASE=http://localhost:5984 bash bootstrap/bootstrap_couchdb.sh

set -euo pipefail

source "$(dirname "$0")/_env.sh"
load_env "$(dirname "$0")/../.env"

# Default to Docker service name — matches how the tools container
# reaches CouchDB. Override with COUCHDB_BASE=http://localhost:5984
# when running directly from the host.
COUCHDB_BASE="${COUCHDB_BASE:-http://memory-vault-couchdb:5984}"

# read_secret() is provided by _env.sh (sourced above): env var -> ${NAME}_FILE
# -> $SECRETS_DIR/<basename> host fallback.

# Read secrets — plain env var wins, then _FILE
COUCHDB_PASSWORD=$(read_secret COUCHDB_PASSWORD)
LIVESYNC_PASSWORD=$(read_secret LIVESYNC_PASSWORD)
PIPELINE_PASSWORD=$(read_secret PIPELINE_PASSWORD)
MCP_PASSWORD=$(read_secret MCP_PASSWORD)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

check_response() {
  local response=$1
  local created_msg=$2
  local exists_msg=$3
  if [ "$response" == "201" ] || [ "$response" == "200" ]; then
    echo "  ✓ $created_msg"
  elif [ "$response" == "412" ] || [ "$response" == "409" ]; then
    echo "  - $exists_msg"
  else
    echo "  ✗ ERROR: unexpected response $response — aborting." >&2
    exit 1
  fi
}

create_db() {
  local db=$1
  echo ""
  echo "Creating vault database: $db..."
  response=$(curl -s -o /dev/null -w "%{http_code}" -X PUT \
    --user "$COUCHDB_USER:$COUCHDB_PASSWORD" \
    "$COUCHDB_BASE/$db" || echo "000")
  check_response "$response" "Created." "Already exists, skipping."
}

set_security_custom() {
  local db=$1
  local admins=$2
  local members=$3
  echo "Setting security on $db..."
  response=$(curl -s -o /dev/null -w "%{http_code}" -X PUT \
    --user "$COUCHDB_USER:$COUCHDB_PASSWORD" \
    "$COUCHDB_BASE/$db/_security" \
    -H "Content-Type: application/json" \
    -d "{
      \"admins\": { \"names\": [$admins], \"roles\": [] },
      \"members\": { \"names\": [$members], \"roles\": [] }
    }" || echo "000")
  check_response "$response" "Done." "Done."
}

create_user() {
  local username=$1
  local password=$2
  local roles=$3
  echo ""
  echo "Creating user: $username..."
  response=$(curl -s -o /dev/null -w "%{http_code}" -X PUT \
    --user "$COUCHDB_USER:$COUCHDB_PASSWORD" \
    "$COUCHDB_BASE/_users/org.couchdb.user:$username" \
    -H "Content-Type: application/json" \
    -d "{
      \"_id\": \"org.couchdb.user:$username\",
      \"name\": \"$username\",
      \"password\": \"$password\",
      \"roles\": [$roles],
      \"type\": \"user\"
    }" || echo "000")
  check_response "$response" "User created." "Already exists, skipping."
}

# =============================================================================
# Section 1 — Core CouchDB setup
# =============================================================================

echo "Configuring CouchDB single node..."
response=$(curl -s -o /dev/null -w "%{http_code}" -X POST \
  --user "$COUCHDB_USER:$COUCHDB_PASSWORD" \
  "$COUCHDB_BASE/_cluster_setup" \
  -H "Content-Type: application/json" \
  -d "{
    \"action\": \"enable_single_node\",
    \"username\": \"$COUCHDB_USER\",
    \"password\": \"$COUCHDB_PASSWORD\",
    \"bind_address\": \"0.0.0.0\",
    \"port\": 5984
  }" || echo "000")
check_response "$response" "Single node configured." "Already configured."

echo ""
echo "Creating _global_changes database..."
response=$(curl -s -o /dev/null -w "%{http_code}" -X PUT \
  --user "$COUCHDB_USER:$COUCHDB_PASSWORD" \
  "$COUCHDB_BASE/_global_changes" || echo "000")
check_response "$response" "Created." "Already exists, skipping."

# =============================================================================
# Section 2 — Users
# =============================================================================

# LiveSync user — needs _admin role for GC, rebuild, Config Doctor.
create_user "$LIVESYNC_USER" "$LIVESYNC_PASSWORD" "\"_admin\""

# Pipeline user — reads raw vault DBs, writes to pipeline-state.
create_user "$PIPELINE_USER" "$PIPELINE_PASSWORD" ""

# MCP user — reads pipeline-state, writes to llm-memory.
create_user "$MCP_USER" "$MCP_PASSWORD" ""

# =============================================================================
# Section 3 — Vault databases
# =============================================================================

create_db "$VAULT_MY"
create_db "$VAULT_PRIVATE"
create_db "$VAULT_LLM"

# =============================================================================
# Section 4 — Pipeline database
# =============================================================================

echo ""
echo "Creating pipeline database: $PIPELINE_DB..."
response=$(curl -s -o /dev/null -w "%{http_code}" -X PUT \
  --user "$COUCHDB_USER:$COUCHDB_PASSWORD" \
  "$COUCHDB_BASE/$PIPELINE_DB" || echo "000")
check_response "$response" "Created." "Already exists, skipping."

# =============================================================================
# Section 5 — Database security
# =============================================================================
#
# my-vault:       livesync (admin+member), pipeline (member)
# llm-memory:     livesync (admin+member), pipeline (member), mcp (member)
# private-vault:  livesync (admin+member), pipeline (member)
# pipeline-state: pipeline (member), mcp (member)

echo ""
set_security_custom "$VAULT_MY" \
  "\"$LIVESYNC_USER\"" \
  "\"$LIVESYNC_USER\", \"$PIPELINE_USER\""

set_security_custom "$VAULT_LLM" \
  "\"$LIVESYNC_USER\"" \
  "\"$LIVESYNC_USER\", \"$PIPELINE_USER\", \"$MCP_USER\""

set_security_custom "$VAULT_PRIVATE" \
  "\"$LIVESYNC_USER\"" \
  "\"$LIVESYNC_USER\", \"$PIPELINE_USER\""

set_security_custom "$PIPELINE_DB" \
  "" \
  "\"$PIPELINE_USER\", \"$MCP_USER\""

# =============================================================================
# Section 6 — Mango indexes
# =============================================================================

echo ""
echo "Creating Mango index on $PIPELINE_DB..."
response=$(curl -s -o /dev/null -w "%{http_code}" -X POST \
  --user "$COUCHDB_USER:$COUCHDB_PASSWORD" \
  "$COUCHDB_BASE/$PIPELINE_DB/_index" \
  -H "Content-Type: application/json" \
  -d '{
    "index": {
      "fields": ["type", "vault", "embedded"]
    },
    "name": "type-vault-embedded",
    "type": "json"
  }' || echo "000")
if [ "$response" == "201" ]; then
  echo "  ✓ Index created."
elif [ "$response" == "200" ]; then
  echo "  - Already exists, skipping."
else
  echo "  ✗ ERROR: unexpected response $response — aborting." >&2
  exit 1
fi

# (type, doc_id) — used by get_note, cleanup_doc, delete_existing_parents.
echo "Creating Mango index (type, doc_id) on $PIPELINE_DB..."
response=$(curl -s -o /dev/null -w "%{http_code}" -X POST \
  --user "$COUCHDB_USER:$COUCHDB_PASSWORD" \
  "$COUCHDB_BASE/$PIPELINE_DB/_index" \
  -H "Content-Type: application/json" \
  -d '{
    "index": {
      "fields": ["type", "doc_id"]
    },
    "name": "type-doc_id",
    "type": "json"
  }' || echo "000")
if [ "$response" == "201" ]; then
  echo "  ✓ Index created."
elif [ "$response" == "200" ]; then
  echo "  - Already exists, skipping."
else
  echo "  ✗ ERROR: unexpected response $response — aborting." >&2
  exit 1
fi

# (type, vault) — used by list_notes_by_metadata and cleanup Mode 2.
echo "Creating Mango index (type, vault) on $PIPELINE_DB..."
response=$(curl -s -o /dev/null -w "%{http_code}" -X POST \
  --user "$COUCHDB_USER:$COUCHDB_PASSWORD" \
  "$COUCHDB_BASE/$PIPELINE_DB/_index" \
  -H "Content-Type: application/json" \
  -d '{
    "index": {
      "fields": ["type", "vault"]
    },
    "name": "type-vault",
    "type": "json"
  }' || echo "000")
if [ "$response" == "201" ]; then
  echo "  ✓ Index created."
elif [ "$response" == "200" ]; then
  echo "  - Already exists, skipping."
else
  echo "  ✗ ERROR: unexpected response $response — aborting." >&2
  exit 1
fi

echo ""
echo "Done."
