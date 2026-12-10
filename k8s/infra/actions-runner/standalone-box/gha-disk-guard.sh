#!/usr/bin/env bash
# Daily disk guard for box31 (10.10.0.31), the standalone GitHub Actions runner
# box. Deployed to /opt/gha-runner/gha-disk-guard.sh; driven by
# gha-disk-guard.timer. See ../STANDALONE-RUNNER-BOX.md ("Disk" operations).
#
# Why this exists: the dind/buildkit sidecars declare VOLUME /var/lib/docker, so
# every runner cycle created anonymous volumes. A `docker rm -f` without -v
# orphaned them and the box filled to 91% (1642 volumes, 294 GB) on 2026-11-28.
# run-slot.sh now removes them itself; this timer is the safety net for anything
# that still leaks (SIGKILLed cycles, host-daemon leftovers, journal growth).
#
# Safety: only ANONYMOUS unused volumes are pruned — named volumes (compose
# project data) are never touched. Volumes of running containers are in use and
# therefore never pruned, so this is safe to run while jobs are executing.
set -euo pipefail

THRESHOLD_PCT=80
LOG_TAG=gha-disk-guard

log() { printf '%s\n' "$*" | systemd-cat -t "$LOG_TAG" -p info; }
logwarn() { printf '%s\n' "$*" | systemd-cat -t "$LOG_TAG" -p warning; }

used_pct() { df --output=pcent / | tail -1 | tr -dc '0-9'; }

before=$(used_pct)
log "start: / at ${before}% used — $(df -h / | tail -1)"

# 1. Anonymous unused volumes (the leak from the dind/buildkit sidecars).
log "volume prune: $(docker volume prune -f 2>&1 | tail -1 || true)"

# 2. Stopped containers, unused images and build cache older than 7 days.
#    `until` keeps images the slots may still need this week; named volumes are
#    NOT removed (system prune without --volumes).
log "system prune: $(docker system prune -f --filter until=168h 2>&1 | tail -1 || true)"

# 3. Journal: cap at 500 MB (it was 1.9 GB and effectively unbounded).
log "journal vacuum: $(journalctl --vacuum-size=500M 2>&1 | tail -1 || true)"

after=$(used_pct)
log "done: / at ${after}% used (was ${before}%) — $(df -h / | tail -1)"

if (( after >= THRESHOLD_PCT )); then
  logwarn "/ is at ${after}% used, above the ${THRESHOLD_PCT}% threshold — investigate"
fi
