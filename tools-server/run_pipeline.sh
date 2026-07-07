#!/usr/bin/env bash
#
# run_pipeline.sh — run the nightly pipeline once, in order.
#
#   sanitize.py  ->  embed.py  ->  cleanup.py
#
# Fail-fast: if a stage exits non-zero the run stops there. Each stage already
# sends its own detailed Slack alert for the failures it catches; on top of
# that, the EXIT trap below sends ONE catch-all Slack alert on ANY non-zero
# exit — so even an uncaught crash, OOM, or config error (which exits before a
# stage's own alert code) still pages you. A flock guard skips the whole run if
# a previous one is still in progress.
#
# Invoked by supercronic (see entrypoint.sh) and safe to run by hand:
#   docker exec -it memory-vault-tools /app/tools-server/run_pipeline.sh
#
set -uo pipefail

# Environment comes from the container directly: supercronic runs jobs with the
# container's own env (and a manual `docker exec` has the live env too), so no
# env-snapshot sourcing is needed.

ts() { date -u +'%Y-%m-%dT%H:%M:%SZ'; }

# Resolve the Slack webhook the same way the pipeline does — plain env var, else
# the *_FILE secret path. Kept self-contained (no read_secret dependency) and
# never errors if it's missing.
_slack_webhook() {
  if [ -n "${SLACK_WEBHOOK:-}" ]; then
    printf '%s' "$SLACK_WEBHOOK"
  elif [ -n "${SLACK_WEBHOOK_FILE:-}" ] && [ -f "${SLACK_WEBHOOK_FILE}" ]; then
    cat "${SLACK_WEBHOOK_FILE}"
  fi
}

# Best-effort Slack post — never errors the script, used for both the catch-all
# failure alert and the L5c "skipped/wedged" alert.
_slack_post() {
  local msg="$1"
  echo "[pipeline $(ts)] ${msg}"
  local hook; hook="$(_slack_webhook)"
  if [ -z "$hook" ]; then
    echo "[pipeline $(ts)] WARNING: no SLACK_WEBHOOK configured — alert NOT sent to Slack."
    return 0
  fi
  if curl -fsS -m 10 -X POST -H 'Content-Type: application/json' \
       --data "$(printf '{"text":"%s"}' "$msg")" "$hook" >/dev/null 2>&1; then
    echo "[pipeline $(ts)] Slack alert sent."
  else
    echo "[pipeline $(ts)] WARNING: Slack alert POST failed."
  fi
}

STAGE="(startup)"
notify_failure() {
  local rc=$?
  # exit 0 = success or the flock "already running" skip (which sends its own
  # alert) — nothing to alert here. NB: this trap never calls `exit`, so it does
  # NOT clobber the script's exit status — a real `exit 1` still propagates.
  [ "$rc" -eq 0 ] && return 0
  _slack_post "✗ memory-vault pipeline FAILED (exit ${rc}) at stage: ${STAGE}. See: docker logs memory-vault-tools"
}
trap notify_failure EXIT

# Single-run lock — non-blocking, so a still-running pipeline makes this
# trigger skip rather than queue up behind it.
exec 9>/tmp/memory-vault-pipeline.lock
if ! flock -n 9; then
  # L5c: a normal run finishes in seconds, so "previous run still in progress" at
  # the next trigger almost always means the prior run is WEDGED (or a manual run
  # collided). Alert on the single skip instead of skipping silently — a wedged
  # pipeline would otherwise stop processing notes nightly with no signal. We
  # exit 0 (a skip is not a failure) so the EXIT trap returns early and does not
  # also fire a FAILED alert.
  _slack_post "⚠ memory-vault pipeline SKIPPED — previous run still in progress (possibly wedged). See: docker logs memory-vault-tools"
  exit 0
fi

echo "[pipeline $(ts)] ===== pipeline run starting ====="
cd /app/pipeline
for stage in sanitize embed cleanup; do
  STAGE="$stage"
  echo "[pipeline $(ts)] >>> ${stage}.py"
  if ! python3 "${stage}.py"; then
    echo "[pipeline $(ts)] !!! ${stage}.py FAILED — stopping run."
    exit 1
  fi
  echo "[pipeline $(ts)] <<< ${stage}.py OK"
done
STAGE="(done)"
echo "[pipeline $(ts)] ===== pipeline run complete ====="
