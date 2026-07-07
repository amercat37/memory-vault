#!/bin/bash
# generate_couchdb_ini.sh
# Generates docker.ini and livesync.ini from templates using .env values.
# Safe to run with CouchDB down — does not make any API calls.
#
# Run this BEFORE docker compose up on a fresh deployment or after a wipe.
# On subsequent runs, skips files that already exist to preserve
# CouchDB-managed values (uuid, secret, hashed password).
#
# Usage:
#   bash bootstrap/generate_couchdb_ini.sh

source "$(dirname "$0")/_env.sh"
load_env "$(dirname "$0")/../.env"

# ---------------------------------------------------------------------------
# Secret reader — mirrors secret_reader.py convention.
# Prefers plain env var, falls back to _FILE, exits with error if neither.
# ---------------------------------------------------------------------------
# read_secret() is provided by _env.sh (sourced above): env var -> ${NAME}_FILE
# -> $SECRETS_DIR/<basename> host fallback.

COUCHDB_PASSWORD=$(read_secret COUCHDB_PASSWORD)

if [ -z "$COUCHDB_CONFIG" ]; then
  echo "ERROR: COUCHDB_CONFIG not set in .env. Aborting."
  exit 1
fi

if [ -z "$COUCHDB_USER" ] || [ -z "$COUCHDB_PASSWORD" ]; then
  echo "ERROR: COUCHDB_USER or COUCHDB_PASSWORD not set or readable. Aborting."
  exit 1
fi

TEMPLATE_DIR="$(dirname "$0")/../couchdb/templates"

if [ ! -d "$TEMPLATE_DIR" ]; then
  echo "ERROR: Template directory not found at $TEMPLATE_DIR. Aborting."
  exit 1
fi

mkdir -p "$COUCHDB_CONFIG"

echo "Checking CouchDB config files..."

if [ ! -f "$COUCHDB_CONFIG/docker.ini" ]; then
  echo "  Generating docker.ini from template..."
  render_template \
    "$TEMPLATE_DIR/docker.ini.template" \
    "$COUCHDB_CONFIG/docker.ini" \
    COUCHDB_USER     "$COUCHDB_USER" \
    COUCHDB_PASSWORD "$COUCHDB_PASSWORD"
  echo "  ✓ docker.ini generated."
else
  echo "  - docker.ini already exists, skipping (preserving CouchDB-managed values)."
fi

if [ ! -f "$COUCHDB_CONFIG/livesync.ini" ]; then
  echo "  Generating livesync.ini from template..."
  CORS_ORIGINS="${COUCHDB_CORS_ORIGINS:-*}"
  render_template \
    "$TEMPLATE_DIR/livesync.ini.template" \
    "$COUCHDB_CONFIG/livesync.ini" \
    COUCHDB_CORS_ORIGINS "$CORS_ORIGINS"
  echo "  ✓ livesync.ini generated."
else
  echo "  - livesync.ini already exists, skipping (preserving CouchDB-managed values)."
fi

echo ""
echo "Done."
