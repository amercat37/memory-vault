#!/bin/bash
# wipe_couchdb_data.sh
# Wipes CouchDB data and config directories, then generates fresh
# docker.ini and livesync.ini from templates using .env values.
#
# After running:
#   1. docker compose up -d
#   2. Run bootstrap/bootstrap_couchdb.sh
#   3. Reconnect Obsidian LiveSync (Config Doctor will restore
#      require_valid_user, max_http_request_size, max_document_size)

# Abort on any error, unset variable, or failed pipeline — a broken wipe must
# NOT silently continue and print "Done." with a half-written CouchDB config
# (e.g. if render_template below fails). Matches every other bootstrap/wipe
# script. Variable references that must degrade to a friendly message instead
# of an "unbound variable" abort use ${VAR:-} explicitly.
set -euo pipefail

source "$(dirname "$0")/../bootstrap/_env.sh"
load_env "$(dirname "$0")/../.env"

# Use the shared file-first read_secret from _env.sh (sourced above). The old
# local override here lacked the $SECRETS_DIR host fallback, so running this
# script on the HOST (where /run/secrets isn't mounted but .env still points
# *_FILE at /run/secrets/...) hard-failed before the ./secrets fallback could
# kick in (L5f). Dropping the override fixes that and keeps one resolver.
COUCHDB_PASSWORD=$(read_secret COUCHDB_PASSWORD)

if [ -z "${COUCHDB_DATA:-}" ] || [ -z "${COUCHDB_CONFIG:-}" ]; then
  echo "ERROR: COUCHDB_DATA or COUCHDB_CONFIG not set in .env. Aborting."
  exit 1
fi

if [ -z "${COUCHDB_USER:-}" ] || [ -z "${COUCHDB_PASSWORD:-}" ]; then
  echo "ERROR: COUCHDB_USER or COUCHDB_PASSWORD not set or readable. Aborting."
  exit 1
fi

# ---------------------------------------------------------------------------
# Path-content guard — same protection the qdrant/ollama wipes already have.
# The -z check above only catches an EMPTY path; a wrong-but-nonempty value
# (e.g. "/", "/home", or a typo'd mount) would otherwise be rm -rf'd. Refuse
# any path that is a known system root or that doesn't contain "couchdb", and
# require it to actually exist, BEFORE deleting anything. The rm lines below
# additionally use ${VAR:?} so an empty value can never expand to "/{*,.[!.]*}".
# ---------------------------------------------------------------------------
for _var in COUCHDB_DATA COUCHDB_CONFIG; do
  _path="${!_var}"
  case "$_path" in
    /|/root|/home|/etc|/usr|/var|/bin|/boot|/lib|/lib64|/sys|/proc|/dev|.|./*|../*)
      echo "ERROR: $_var='$_path' looks dangerous (system root or relative path). Aborting." >&2
      exit 1
      ;;
  esac
  case "$_path" in
    *couchdb*)
      ;;
    *)
      echo "ERROR: $_var='$_path' does not contain 'couchdb' — unexpected path. Aborting." >&2
      exit 1
      ;;
  esac
  if [ ! -d "$_path" ]; then
    echo "ERROR: $_var='$_path' does not exist or is not a directory. Aborting." >&2
    exit 1
  fi
done

TEMPLATE_DIR="$(dirname "$0")/../couchdb/templates"

# ---------------------------------------------------------------------------
# Confirmation — this is destructive and irreversible
# ---------------------------------------------------------------------------
echo "WARNING: This will permanently wipe ALL CouchDB data and config."
echo "  Data:   $COUCHDB_DATA"
echo "  Config: $COUCHDB_CONFIG"
echo ""
echo "Make sure CouchDB is stopped before proceeding."
echo ""
if [ "${1:-}" = "--yes" ]; then
  confirm="yes"
else
  read -p "Type 'yes' to confirm: " confirm || confirm=""
fi
if [ "$confirm" != "yes" ]; then
  echo "Aborted."
  exit 1
fi
echo ""

# ---------------------------------------------------------------------------
# Wipe
# ---------------------------------------------------------------------------
echo "Wiping CouchDB data..."
rm -rf "${COUCHDB_DATA:?}"/{*,.[!.]*} 2>/dev/null || true
if [ -n "$(find "$COUCHDB_DATA" -mindepth 1 -print -quit)" ]; then
  echo "  ✗ ERROR: $COUCHDB_DATA not empty after wipe — insufficient permissions? (run with sudo)" >&2
  exit 1
fi
echo "  ✓ Data directory wiped."

echo "Wiping CouchDB config..."
rm -rf "${COUCHDB_CONFIG:?}"/{*,.[!.]*} 2>/dev/null || true
if [ -n "$(find "$COUCHDB_CONFIG" -mindepth 1 -print -quit)" ]; then
  echo "  ✗ ERROR: $COUCHDB_CONFIG not empty after wipe — insufficient permissions? (run with sudo)" >&2
  exit 1
fi
echo "  ✓ Config directory wiped."

# ---------------------------------------------------------------------------
# Generate ini files from templates
# ---------------------------------------------------------------------------
echo ""
echo "Generating docker.ini..."
render_template \
  "$TEMPLATE_DIR/docker.ini.template" \
  "$COUCHDB_CONFIG/docker.ini" \
  COUCHDB_USER     "$COUCHDB_USER" \
  COUCHDB_PASSWORD "$COUCHDB_PASSWORD"
echo "  ✓ docker.ini generated."

echo "Generating livesync.ini..."
CORS_ORIGINS="${COUCHDB_CORS_ORIGINS:-*}"
render_template \
  "$TEMPLATE_DIR/livesync.ini.template" \
  "$COUCHDB_CONFIG/livesync.ini" \
  COUCHDB_CORS_ORIGINS "$CORS_ORIGINS"
echo "  ✓ livesync.ini generated."

echo ""
echo "Done. Next steps:"
echo "  1. docker compose up -d"
echo "  2. COUCHDB_BASE=http://localhost:5984 bash bootstrap/bootstrap_couchdb.sh"
echo "  3. Reconnect Obsidian LiveSync and run Config Doctor"
