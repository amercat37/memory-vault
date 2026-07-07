#!/bin/bash
# _env.sh — shared .env loader for the bootstrap scripts.
#
# Sourced by the bootstrap scripts; defines load_env().
#
# Precedence (highest first):
#   1. The existing environment (exports, runtime VAR=x prefixes, and
#      docker-compose env_file injection) — always wins.
#   2. Values from the .env file — fill in what the environment didn't set.
#   3. Each script's own ${VAR:-default} fallbacks — last resort.
#
# Why a loader instead of `source .env`:
#   - `source` aborts under `set -e` when .env is absent — e.g. inside the
#     tools container, where the vars are injected via env_file and no .env
#     file is present. That abort is bug #2.
#   - `source` of plain KEY=value lines OVERWRITES already-set env vars,
#     inverting the precedence above and silently breaking documented
#     runtime overrides like `QDRANT_URL=http://localhost:6333 bash ...`.
#
# Parsing notes:
#   - Skips blank lines and full-line `#` comments.
#   - Strips inline comments that follow whitespace (`VAR=val # note`),
#     matching how `source` treated them. A `#` with no preceding
#     whitespace is kept as part of the value (e.g. passwords).
#   - Handles leading/trailing whitespace. Does NOT strip surrounding
#     quotes or handle a tab before `#` (neither is used by this .env).

load_env() {
  local env_file="$1" line key cur
  [ -f "$env_file" ] || return 0                          # no file (e.g. container) -> nothing to do
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line#"${line%%[![:space:]]*}"}"               # strip leading whitespace
    case "$line" in ''|'#'*) continue ;; esac             # blank or full-line comment
    case "$line" in *' #'*) line="${line%% #*}" ;; esac    # strip inline comment (space-#)
    line="${line%"${line##*[![:space:]]}"}"               # strip trailing whitespace
    case "$line" in *=*) ;; *) continue ;; esac           # must be KEY=VALUE
    key="${line%%=*}"
    cur="${!key:-}"
    if [ -z "$cur" ]; then export "$line"; fi             # env wins: set only if unset/empty
  done < "$env_file"
}

# render_template TEMPLATE_FILE OUT_FILE KEY1 VALUE1 [KEY2 VALUE2 ...]
#
# Substitutes each __KEY__ placeholder in TEMPLATE_FILE with its VALUE and
# writes the result atomically to OUT_FILE. Replaces the old per-script
# `sed -e "s/__X__/$VAL/g"`, which silently corrupts any value containing
# '/', '&', or '\' — for the CouchDB admin password that means writing the
# WRONG credential into docker.ini and locking CouchDB out.
#
# Substitution is done in python via argv with str.replace, which is a
# literal replacement: no value character is special. Both bash ${var//x/y}
# (treats '&' in the replacement as the matched text) and sed fail this;
# python is the only method that passes the full adversarial battery in
# automated_tests/render_template_test.sh — DO NOT swap it back to sed/bash.
#
# python3 is required (present in the tools image and used throughout the
# pipeline). If it's missing the script fails loudly (command not found)
# rather than writing a corrupt file. Aborts if any __PLACEHOLDER__ is left
# unfilled, so a typo/missing value can never reach docker.ini silently.
render_template() {
  local tpl="$1" out="$2"; shift 2
  python3 - "$tpl" "$out" "$@" <<'PY'
import sys, os, re, tempfile
tpl_path, out_path = sys.argv[1], sys.argv[2]
args = sys.argv[3:]
if len(args) % 2 != 0:
    sys.stderr.write("render_template: odd number of KEY/VALUE arguments\n")
    sys.exit(2)
with open(tpl_path) as f:
    s = f.read()
for i in range(0, len(args), 2):
    s = s.replace("__" + args[i] + "__", args[i + 1])
leftover = re.search(r"__[A-Z][A-Z0-9_]*__", s)
if leftover:
    sys.stderr.write(
        f"render_template: unfilled placeholder {leftover.group(0)} in {tpl_path}\n"
    )
    sys.exit(3)
d = os.path.dirname(os.path.abspath(out_path))
fd, tmp = tempfile.mkstemp(dir=d)
try:
    with os.fdopen(fd, "w") as f:
        f.write(s)
    os.replace(tmp, out_path)   # atomic — never leaves a half-written ini
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PY
}

# ---------------------------------------------------------------------------
# Secrets — single resolver shared by all bootstrap/wipe scripts.
#
# read_secret NAME resolves FILE-FIRST (L5f — Docker official-image convention,
# matching pipeline/secret_reader.py so Python and shell never disagree on which
# value a secret resolves to), in order:
#   1. the file at $NAME_FILE  (/run/secrets/... inside containers)
#   2. $SECRETS_DIR/<basename of $NAME_FILE>        — HOST fallback for when
#      /run/secrets isn't mounted (running bootstrap/wipe directly on the host)
#   3. a plain env var  $NAME                       — last-resort override
#   4. otherwise: error and exit 1
#
# File-first means a mounted secret is never shadowed by a stale exported
# variable of the same name (the previous env-first order could).
#
# SECRETS_DIR defaults to the repo's ./secrets, derived from THIS file's own
# location so it's independent of the caller's CWD. Inside a container that
# path (/app/secrets) doesn't exist, so the default resolves to "" and step 3
# is simply skipped — the /run/secrets _FILE from step 2 is used, unchanged.
# Override SECRETS_DIR to keep secrets somewhere else.
# ---------------------------------------------------------------------------
if [ -z "${SECRETS_DIR:-}" ]; then
  # `|| true` keeps this safe under `set -e` when ../secrets doesn't exist
  # (e.g. in the container) — SECRETS_DIR just stays empty and step 3 is skipped.
  SECRETS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../secrets" 2>/dev/null && pwd || true)"
fi

read_secret() {
  local name="$1"
  local file_var="${name}_FILE"

  if [ -n "${!file_var:-}" ] && [ -f "${!file_var}" ]; then
    cat "${!file_var}"
  elif [ -n "${!file_var:-}" ] && [ -n "${SECRETS_DIR:-}" ] && [ -f "${SECRETS_DIR}/$(basename "${!file_var}")" ]; then
    cat "${SECRETS_DIR}/$(basename "${!file_var}")"
  elif [ -n "${!name:-}" ]; then
    echo "${!name}"
  else
    echo "ERROR: secret '$name' not found — no ${file_var} file, no ${SECRETS_DIR:-<unset>}/ fallback, no \$$name env var." >&2
    exit 1
  fi
}
