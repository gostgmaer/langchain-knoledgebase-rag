#!/bin/sh
# Copies database dumps to OFFSITE_TARGET (an rclone destination such as "offsite:bucket/folder"). Only adds
# files: nothing at the destination is deleted, so losing or emptying this server cannot empty the copy too.
# Set how long copies are kept with the destination's own lifecycle rule.
set -eu

: "${OFFSITE_TARGET:?Set OFFSITE_TARGET, for example offsite:my-bucket/ragdb}"
INTERVAL_SECONDS="${OFFSITE_INTERVAL_SECONDS:-3600}"

while true; do
  # --min-age: a dump that is still being written is left for the next round.
  if rclone copy /backups "$OFFSITE_TARGET" --include "*.dump" --min-age 15m --immutable; then
    echo "[$(date -u +%FT%TZ)] Off-site copy is up to date"
  else
    echo "[$(date -u +%FT%TZ)] Off-site copy FAILED, trying again in ${INTERVAL_SECONDS}s" >&2
  fi
  sleep "$INTERVAL_SECONDS"
done
