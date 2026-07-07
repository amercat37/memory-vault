#!/usr/bin/env bash
#
# entrypoint.sh — tools / pipeline container.
#
# Runs supercronic in the foreground (PID 1) to fire the nightly pipeline on
# schedule, while staying available for manual access:
#
#   docker exec -it <container> bash
#   docker exec -it <container> /app/tools-server/run_pipeline.sh   # run now
#   docker exec -it <container> python3 pipeline/sanitize.py
#   docker exec -it <container> bash wipe/wipe_couchdb_data.sh
#
# supercronic runs each job with the CONTAINER's own environment and logs job
# output to stdout — so, unlike stock cron, there's no env-snapshot file and no
# /proc/1/fd/1 redirect. The schedule comes from PIPELINE_CRON (a 5-field cron
# spec, e.g. "0 2 * * *"). Empty/unset => no scheduled run, container still up.
#
# Bootstrap scripts are intentionally NOT run here — they're one-time setup,
# run manually (e.g. docker exec -it <container> bash bootstrap/bootstrap_all.sh).
#
set -euo pipefail

CRON_SPEC="${PIPELINE_CRON:-}"
CRONTAB=/etc/supercronic/pipeline.cron

echo "Run on demand: docker exec -it <container> /app/tools-server/run_pipeline.sh"

if [ -n "$CRON_SPEC" ]; then
  mkdir -p "$(dirname "$CRONTAB")"
  # supercronic crontab: standard 5-field spec, no user column.
  printf '%s /app/tools-server/run_pipeline.sh\n' "$CRON_SPEC" > "$CRONTAB"
  echo "Pipeline scheduled: '$CRON_SPEC'  (sanitize -> embed -> cleanup)"
  echo "Tools container ready (supercronic foreground)."
  # Absolute path is required: as PID 1 supercronic's reaper re-execs itself via
  # os.Args[0] with syscall.Exec (no PATH lookup), so a bare "supercronic" would
  # fail with "Failed to fork exec: no such file or directory".
  exec /usr/local/bin/supercronic "$CRONTAB"
else
  echo "PIPELINE_CRON not set — no scheduled run; container up for manual use."
  exec tail -f /dev/null
fi
