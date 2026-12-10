#!/usr/bin/env bash
# One ephemeral GitHub Actions runner cycle for instance "<repo>-<slot>" on
# box31 (10.10.0.31). systemd restarts us, so each slot is a continuously-online
# idle worker that runs exactly one job per registration (ARC-pod parity, incl.
# per-slot dind). Deployed to /opt/gha-runner/run-slot.sh — see
# ../STANDALONE-RUNNER-BOX.md for context and operations.
set -euo pipefail

INSTANCE="${1:?instance, e.g. lawncare-saas-1}"
REPO="${INSTANCE%-*}"
OWNER="andrewthetechie"
RUNNER_IMAGE="ghcr.io/falcondev-oss/actions-runner:2.338.2"
DIND_IMAGE="docker:dind"
BUILDKIT_IMAGE="moby/buildkit@sha256:28a898719c18a33f4e8000685287fa36fd0dd9560c6440227d3a732d79bb41d8"  # v0.32.2, same digest as ARC
HOST_LAN_IP="10.10.0.31"
REGISTRY_LOCAL_HOST="registry-local.registry-cache.svc.cluster.local"
# Container DNS. Docker's default copies /run/systemd/resolve/resolv.conf, which
# on this box lists only the DHCP secondary 10.10.98.253. That server answers
# NXDOMAIN for most of the LAN-only *.herrington.services zone, and glibc does
# NOT fall through to the next nameserver on NXDOMAIN, so every job step that
# called one of those names failed: `getaddrinfo ENOTFOUND
# flakes.herrington.services` killed each FlakeRadar report this box picked up
# (~20% of them).
#
# 10.10.0.35 is resolved's per-link primary for br0: it answers the whole
# herrington.services zone and public names. It must be FIRST (NXDOMAIN from a
# later server is not retried); 10.10.98.253 stays as a fallback.
#
# The file is bind-mounted rather than passed as --dns because Docker rejects
# `--dns` together with `--network host` / `--network container:` ("conflicting
# options: dns and the network mode"), and every container below uses one of
# those two modes.
RESOLV_FILE="/etc/gha-runner/resolv.conf"
RESOLV_ARGS=(-v "${RESOLV_FILE}:/etc/resolv.conf:ro")
# dind attaches to the default bridge, where --dns IS allowed; that also gives
# job containers spawned inside dind the LAN resolver.
DIND_DNS_ARGS=(--dns 10.10.0.35 --dns 10.10.98.253)
# Unique per cycle: an unclean exit (SIGKILL, reboot) leaves the ephemeral
# runner registered, and a static name would then collide forever with the
# next registration ("A runner exists with the same name").
RUNNER_NAME="box31-${INSTANCE}-$(date +%s)"
# Prefix matching this slot's previous box31 registrations (any cycle ts).
NAME_PREFIX="box31-${INSTANCE}-"
# Repos whose CI uses docker/buildx; space-game is rust-only.
DOCKER_REPOS=" lawncare-saas womens-fantasy-sports writers-app "
# Box-unique label in addition to the repo label: lets tests force jobs onto
# this box (a job's runs-on label list must be a SUBSET of the runner's). The
# repo label keeps normal production routing identical to the ARC scale set.
BOX_LABEL=box31

STATE="/var/lib/gha-runner/${INSTANCE}"
WORK="${STATE}/work"
DIND_RUN="${STATE}/dind-run"
DIND_NAME="gha-dind-${INSTANCE}"
BUILDKIT_NAME="gha-buildkit-${INSTANCE}"
RUNNER_CT="gha-runner-${INSTANCE}"

cleanup() {
  # -v is REQUIRED: docker:dind and moby/buildkit declare VOLUME /var/lib/docker,
  # so every `docker run` creates an anonymous volume. Plain `docker rm -f`
  # orphans it and the box leaked ~180 MB per cycle (1642 volumes / 294 GB
  # found 2026-11-28) until nothing was left. -v removes the container's
  # anonymous volumes with it.
  docker rm -fv "$RUNNER_CT" "$BUILDKIT_NAME" "$DIND_NAME" >/dev/null 2>&1 || true
  # Belt-and-braces: only ANONYMOUS unused volumes are pruned here (never named
  # ones), and volumes of live sibling slots are in use, so they are safe.
  docker volume prune -f >/dev/null 2>&1 || true
  rm -rf "$STATE"
}
# clear any leftovers from a SIGKILLed previous cycle, then start fresh
cleanup
trap cleanup EXIT
mkdir -p "$WORK" "$DIND_RUN"
# config.sh/run.sh run as image user "runner" — uid 1001 in this image, NOT the
# host's uid of the same name (uid 1000). _work is additionally bind-mounted
# into dind and into job containers that may run as root, so it is 0777;
# everything else is owned by the runner uid.
chown -R 1001:1001 "$STATE"
chmod 0777 "$WORK"

INSTALLATION_TOKEN="$(/opt/gha-runner/installation-token.sh)"
TOKEN="$(/opt/gha-runner/mint-token.sh "$REPO")"

# Delete stale box31 registrations left behind by unclean exits of this slot
# (an ephemeral runner removed cleanly removes itself). A still-ONLINE runner
# cannot be deleted (GitHub 400), which protects any live sibling; failures
# here are logged, never fatal — registration proceeds regardless.
remove_stale_runners() {
  local ids
  ids=$(curl -sfS -H "Authorization: Bearer ${INSTALLATION_TOKEN}" \
    -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/${OWNER}/${REPO}/actions/runners" \
    | jq -r --arg p "$NAME_PREFIX" \
      '.runners[] | select(.name | startswith($p)) | select(.status != "online") | .id') || return 0
  local id
  for id in $ids; do
    curl -sfS -X DELETE \
      -H "Authorization: Bearer ${INSTALLATION_TOKEN}" \
      -H "Accept: application/vnd.github+json" \
      "https://api.github.com/repos/${OWNER}/${REPO}/actions/runners/$id" >/dev/null \
      || echo "stale-runner delete failed (id $id)" >&2
  done
}

if [[ "$DOCKER_REPOS" == *" $REPO "* ]]; then
  # Per-slot dind: isolated daemon + netns => no host-port collisions between
  # concurrent jobs (compose files publish :80/:443/:5432/...).
  docker run -d --name "$DIND_NAME" --privileged \
    -v "$WORK:/home/runner/_work" \
    -v "$DIND_RUN:/var/run" \
    -v /etc/gha-runner/dind-daemon.json:/etc/docker/daemon.json:ro \
    --add-host "${REGISTRY_LOCAL_HOST}:${HOST_LAN_IP}" \
    "${DIND_DNS_ARGS[@]}" \
    "$DIND_IMAGE" dockerd --host=unix:///var/run/docker.sock --group=123 >/dev/null

  # Wait for dockerd (mirrors ARC's RUNNER_WAIT_FOR_DOCKER_IN_SECONDS).
  ready=0
  for _ in $(seq 1 60); do
    if docker exec "$DIND_NAME" docker version >/dev/null 2>&1; then ready=1; break; fi
    sleep 2
  done
  [[ "$ready" == 1 ]] || { echo "dockerd did not come up" >&2; exit 1; }

  # Per-slot buildkitd sharing dind's netns (BUILDKIT_HOST=tcp://127.0.0.1:1234).
  docker run -d --name "$BUILDKIT_NAME" --privileged \
    --network "container:${DIND_NAME}" \
    -v /etc/gha-runner/buildkitd.toml:/etc/buildkit/buildkitd.toml:ro \
    "${RESOLV_ARGS[@]}" \
    "$BUILDKIT_IMAGE" --addr tcp://127.0.0.1:1234 --config /etc/buildkit/buildkitd.toml >/dev/null

  # Wait for buildkitd to listen before registering (observed race: job steps
  # hit a still-starting buildkitd on a loaded box).
  bkready=0
  for _ in $(seq 1 30); do
    if docker exec "$DIND_NAME" sh -c "command -v bash >/dev/null 2>&1 || apk add --no-cache bash >/dev/null 2>&1; timeout 2 bash -c 'cat < /dev/null > /dev/tcp/127.0.0.1/1234'" >/dev/null 2>&1; then bkready=1; break; fi
    sleep 2
  done
  [[ "$bkready" == 1 ]] || { echo "buildkitd did not come up" >&2; exit 1; }

  NET_ARGS=(--network "container:${DIND_NAME}" --group-add 123
            -v "$DIND_RUN:/var/run" -v "$WORK:/home/runner/_work")
  ENV_ARGS=(-e DOCKER_HOST=unix:///var/run/docker.sock
            -e BUILDKIT_HOST=tcp://127.0.0.1:1234)
else
  NET_ARGS=(--network host -v "$WORK:/home/runner/_work")
  ENV_ARGS=()
fi

remove_stale_runners

# Ephemeral runner: registers (label = repo name, same pool as the ARC scale
# set), idles until it takes ONE job, then exits and de-registers itself. The
# token expires after registration, which is fine — runners hold their own
# session credentials.
docker run --rm --name "$RUNNER_CT" \
  "${NET_ARGS[@]}" "${ENV_ARGS[@]}" \
  "${RESOLV_ARGS[@]}" \
  -e RUNNER_TOKEN="$TOKEN" \
  -e GITHUB_URL="https://github.com/${OWNER}/${REPO}" \
  -e RUNNER_NAME="$RUNNER_NAME" \
  -e LABELS="$REPO,$BOX_LABEL" \
  -e CUSTOM_ACTIONS_RESULTS_URL="https://actions-cache.herrington.services/" \
  --entrypoint /bin/bash \
  "$RUNNER_IMAGE" -c './config.sh --unattended --url "$GITHUB_URL" \
      --token "$RUNNER_TOKEN" --name "$RUNNER_NAME" --labels "$LABELS" \
      --ephemeral --work /home/runner/_work && exec ./run.sh'

# The ephemeral runner normally de-registers itself on clean exit; delete this
# cycle's registration here too in case it exited some other way (offline
# entries only — a live runner's id is never matched here).
remove_stale_runners
