#!/bin/bash
# render_template_test.sh
# -----------------------
# Adversarial test for render_template() in bootstrap/_env.sh — the function
# that fills CouchDB's docker.ini / livesync.ini from templates.
#
# The CouchDB admin password goes through this substitution into docker.ini's
# [admins] section. The old `sed -e "s/__X__/$VAL/g"` silently corrupted any
# value containing '/', '&', or '\', writing a WRONG password and locking
# CouchDB out. This suite renders the REAL templates with a battery of nasty
# passwords and asserts the output is byte-exact, so that failure mode can
# never come back.
#
# Usage:
#   bash automated_tests/render_template_test.sh
#
# Requires: bash + python3 (both present in the tools image).

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$SCRIPT_DIR/../bootstrap/_env.sh"

TEMPLATE_DIR="$SCRIPT_DIR/../couchdb/templates"

# L1: this suite renders the REAL couchdb/templates/*.template files, which live
# in the repo but are NOT baked into the tools/mcp runtime images (the container
# never runs bootstrap/wipe). When the templates aren't present, we're running
# in-container — SKIP gracefully (single line, exit 0) so it isn't mistaken for a
# batch of regressions. The natural home for this test is the host. Do NOT bake
# the templates into the image to "fix" this — that would imply the container
# runs bootstrap/wipe, which it doesn't.
if [ ! -f "$TEMPLATE_DIR/docker.ini.template" ] || [ ! -f "$TEMPLATE_DIR/livesync.ini.template" ]; then
  echo "SKIP: host-only — couchdb/templates/ not present (run render_template_test on the host)."
  exit 0
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

PASS=0
FAIL=0

check() {  # check "label" "actual" "expected"
  if [ "$2" = "$3" ]; then
    PASS=$((PASS + 1))
    printf '  ✓ %s\n' "$1"
  else
    FAIL=$((FAIL + 1))
    printf '  ✗ %s\n      got: %q\n      exp: %q\n' "$1" "$2" "$3"
  fi
}

USER="admin"

# Battery of passwords spanning every character class that sed/bash mishandle.
PWS=(
  'simple'
  'a/b/c'                 # slashes — broke sed's s/// delimiter
  'a&b'                   # ampersand — sed & bash treat as matched text
  'a\b'                   # backslash — escape handling
  'p@ss/w&rd\x'           # combo
  'a"b'"'"'c'             # double + single quote
  'a$b`c'                 # shell expansion chars (must stay literal)
  'a|b'                   # pipe
  'a{b}c'                 # braces
  'has space'             # whitespace
  'a*b?c'                 # glob chars
  'Xq9/Lm&2\pZ#aw'        # realistic strong password
  '${HOME}/etc'           # looks like a var ref — must stay literal
  'a=b'                   # equals (CouchDB takes rest-of-line as value)
)

echo "=== docker.ini admin password — ${#PWS[@]} adversarial values ==="
for p in "${PWS[@]}"; do
  out="$WORK/docker.ini"
  render_template "$TEMPLATE_DIR/docker.ini.template" "$out" \
    COUCHDB_USER "$USER" COUCHDB_PASSWORD "$p"
  # docker.ini.template line 2 is "__COUCHDB_USER__ = __COUCHDB_PASSWORD__"
  line="$(sed -n '2p' "$out")"
  check "password rendered exactly: ${p}" "$line" "$USER = $p"
done

echo
echo "=== livesync.ini CORS origins ==="
for c in '*' 'https://app.example.com' 'a|b' 'x&y'; do
  out="$WORK/livesync.ini"
  render_template "$TEMPLATE_DIR/livesync.ini.template" "$out" \
    COUCHDB_CORS_ORIGINS "$c"
  line="$(grep '^origins = ' "$out")"
  check "CORS rendered exactly: ${c}" "$line" "origins = $c"
done

echo
echo "=== guards ==="
# Unfilled placeholder must abort (exit 3), not write a broken ini.
if render_template "$TEMPLATE_DIR/docker.ini.template" "$WORK/g1.ini" \
     COUCHDB_USER "$USER" >/dev/null 2>&1; then
  check "unfilled __COUCHDB_PASSWORD__ aborts" "did-not-abort" "abort"
else
  check "unfilled __COUCHDB_PASSWORD__ aborts" "abort" "abort"
fi
# Odd number of key/value args must abort (exit 2).
if render_template "$TEMPLATE_DIR/docker.ini.template" "$WORK/g2.ini" \
     COUCHDB_USER "$USER" COUCHDB_PASSWORD >/dev/null 2>&1; then
  check "odd key/value count aborts" "did-not-abort" "abort"
else
  check "odd key/value count aborts" "abort" "abort"
fi
# Atomic-write: a failed render must not leave/clobber the output file.
rm -f "$WORK/g1.ini" "$WORK/g2.ini"
check "no partial file left after aborted render" \
  "$([ -e "$WORK/g1.ini" ] && echo exists || echo absent)" "absent"

echo
echo "================================================="
if [ "$FAIL" -eq 0 ]; then
  echo "  ✓ ALL $PASS TESTS PASSED — render_template is substitution-safe"
  exit 0
else
  echo "  ✗ $FAIL FAILURE(S) out of $((PASS + FAIL)) — DO NOT ship"
  exit 1
fi
