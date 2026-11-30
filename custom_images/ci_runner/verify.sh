#!/usr/bin/env bash
# Verifies a built ci_runner image with the real GitHub Actions and the real
# step guards of the workflows.
#
#   ./verify.sh IMAGE [--platform linux/amd64]
#
# The versions come from requirements.ini, so a refresh of that file keeps the
# checks correct. The image is correct when each action finds its tool in the
# image and prints that it found it. A check that reports a download shows a
# stale pin or a wrong install path. Each action runs in a new container, so a
# download of one run cannot satisfy the next run. The command exits with
# status 1 when one check fails.
set -euo pipefail

image=${1:?usage: verify.sh IMAGE [--platform linux/amd64]}
platform=linux/amd64
[ "${2:-}" = "--platform" ] && platform=$3

here=$(cd "$(dirname "$0")" && pwd)
# The versions of the image, exported for the containers.
set -a
eval "$(python3 "$here/refresh.py" vars)"
set +a

# The actions, at the tags that the workflows use.
actions=(
    "actions/setup-node v7.1.0 setup-node-v7"
    "actions/setup-python v7.1.0 setup-python-v7"
    "astral-sh/setup-uv v7.6.0 setup-uv-v7"
    "astral-sh/setup-uv v10.4.0 setup-uv-v10"
    "oven-sh/setup-bun v2.2.0 setup-bun-v2"
)

work=$(mktemp -d)
cleanup() { rm -rf "$work"; }
trap cleanup EXIT
mkdir -p "$work/actions"
for spec in "${actions[@]}"; do
    read -r repo tag name <<<"$spec"
    git -c advice.detachedHead=false clone -q --depth 1 --branch "$tag" \
        "https://github.com/$repo" "$work/actions/$name" 2>/dev/null
done

bad_groups=0

# in_container [USER] : run a script from standard input in a new container.
# The exit status is the status of the script.
in_container() {
    local user=${1:-}
    shift || true
    docker run --rm -i --platform "$platform" -v "$work/actions:/actions:ro" \
        -e NODE_VERSIONS -e PYTHON_VERSIONS -e UV_VERSIONS -e UV_LATEST -e UV_PINNED \
        -e UV_PYTHON -e BUN_VERSION -e COMPOSE_VERSION -e RCLONE_PIN -e BATS_VERSION \
        -e GH_VERSION -e YQ_VERSION -e PLAYWRIGHT_VERSION -e PLAYWRIGHT_NODE_VERSION \
        -e RUST_SPEC -e RUST_FILE_CHANNEL \
        ${user:+--user "$user"} --entrypoint bash "$image" -s "$@"
}

# action DIR EXPECT [--path=DIR] [--output=NAME=VALUE] [--env=NAME=VALUE] [INPUT=VALUE ...]
# Runs one action in a new container. The log must contain EXPECT.
action() {
    local dir=$1 expect=$2
    shift 2
    echo "== $dir: $* =="
    local status=0
    in_container runner "$dir" "$expect" "$@" <<'INNER' || status=$?
set -u
fail=0
pass() { echo "PASS  $1"; }
failed() { echo "FAIL  $1${2:+: $2}"; fail=$((fail + 1)); }
# A value in $GITHUB_OUTPUT or $GITHUB_ENV is `name=value` on one line, or
# `name<<delimiter` with the value on the next line.
file_has() {
    local file=$1 setting=$2
    local name=${setting%%=*} value=${setting#*=} marker
    grep -qFx -- "$setting" "$file" && return 0
    marker=$(sed -nE "s/^${name}<<(ghadelimiter_[0-9a-f-]+)\$/\\1/p" "$file" | head -1)
    [ -n "$marker" ] && grep -A1 -- "^${name}<<${marker}\$" "$file" | sed -n 2p | grep -qFx -- "$value"
}
dir=$1; expect=$2; shift 2
paths=(); outputs=(); envs=()
inputs=()
for arg in "$@"; do
    case "$arg" in
        --path=*) paths+=("${arg#--path=}") ;;
        --output=*) outputs+=("${arg#--output=}") ;;
        --env=*) envs+=("${arg#--env=}") ;;
        *) inputs+=("$arg") ;;
    esac
done

node=/home/runner/externals/node24/bin/node
export GITHUB_ACTIONS=true
export RUNNER_TEMP=/tmp/verify RUNNER_OS=Linux
export GITHUB_ENV=/tmp/verify/env GITHUB_PATH=/tmp/verify/path
export GITHUB_OUTPUT=/tmp/verify/output GITHUB_STATE=/tmp/verify/state
export GITHUB_WORKSPACE=/home/runner/_work/verify
export GITHUB_SERVER_URL=https://github.com GITHUB_REPOSITORY=example/example
export GITHUB_RUN_ID=1 GITHUB_RUN_ATTEMPT=1 RUNNER_DEBUG=1
case "$(uname -m)" in
    x86_64) export RUNNER_ARCH=X64 ;;
    aarch64) export RUNNER_ARCH=ARM64 ;;
esac
mkdir -p "$RUNNER_TEMP" "$GITHUB_WORKSPACE"
: > "$GITHUB_PATH"; : > "$GITHUB_ENV"; : > "$GITHUB_OUTPUT"; : > "$GITHUB_STATE"

# The runner gives each input of an action to the action, with the default of
# action.yml when the step does not set the input. An action that reads a
# boolean input stops when the input is missing. Supply the defaults here.
defaults=()
while IFS= read -r line; do defaults+=("$line"); done < <(
    awk '
        /^inputs:/ { inside = 1; next }
        inside && /^[^ ]/ { exit }
        inside && /^  [A-Za-z0-9_-]+:/ { name = $1; sub(/:$/, "", name); next }
        inside && name != "" && /^    default:/ {
            value = $0
            sub(/^    default:[ ]*/, "", value)
            gsub(/^["\x27]|["\x27]$/, "", value)
            print "INPUT_" toupper(name) "=" value
        }
    ' "/actions/$dir/action.yml" | while IFS= read -r line; do
        value=${line#*=}
        case "$value" in
            *'${{ github.workspace }}'*) value=${value//'${{ github.workspace }}'/$GITHUB_WORKSPACE} ;;
            *'${{ runner.temp }}'*) value=${value//'${{ runner.temp }}'/$RUNNER_TEMP} ;;
            *'${{ github.token }}'*) value="" ;;
            *'${{'*) continue ;;
        esac
        printf '%s=%s\n' "${line%%=*}" "$value"
    done
)

main=$(awk '/^runs:/{f=1;next} f&&/^[^ ]/{exit} f&&/main:/{gsub(/[\x27"]/,"",$2); print $2; exit}' "/actions/$dir/action.yml")
log=$(cd "$GITHUB_WORKSPACE" && env "${defaults[@]}" "${inputs[@]}" \
    GITHUB_ACTION_PATH="/actions/$dir" "$node" "/actions/$dir/$main" 2>&1) || true
short=$(grep -vE "^::debug::|punycode|trace-deprecation" <<<"$log" | tail -6 | tr '\n' ' ')
if grep -qF -- "$expect" <<<"$log" \
    && ! grep -qiE "Downloading|Download from|downloaded to|Attempting to download" <<<"$log"; then
    pass "$dir: $expect"
else
    failed "$dir: $expect" "log: $short"
fi
for path in "${paths[@]}"; do
    if grep -qFx -- "$path" "$GITHUB_PATH"; then pass "PATH has $path"
    else failed "PATH has $path" "PATH file: $(tr '\n' ' ' < "$GITHUB_PATH")"; fi
done
for output in "${outputs[@]}"; do
    if file_has "$GITHUB_OUTPUT" "$output"; then pass "output $output"
    else failed "output $output" "output file: $(tr '\n' ' ' < "$GITHUB_OUTPUT")"; fi
done
for setting in "${envs[@]}"; do
    if file_has "$GITHUB_ENV" "$setting"; then pass "env $setting"
    else failed "env $setting" "env file: $(tr '\n' ' ' < "$GITHUB_ENV")"; fi
done
exit "$fail"
INNER
    [ "$status" -eq 0 ] || bad_groups=$((bad_groups + 1))
}

# Run the script of a group. Count the group when its script fails.
group() {
    local status=0
    "$@" || status=$?
    [ "$status" -eq 0 ] || bad_groups=$((bad_groups + 1))
}

cache=/opt/hostedtoolcache
arch=$(docker run --rm --platform "$platform" --entrypoint uname "$image" -m)
case "$arch" in
    x86_64) tc=x64; uv_tc=x86_64 ;;
    aarch64) tc=arm64; uv_tc=aarch64 ;;
    *) echo "unsupported architecture $arch" >&2; exit 2 ;;
esac

echo "#### The real setup actions. Each one must find its tool in the image."
for version in $NODE_VERSIONS; do
    major=${version%%.*}
    action setup-node-v7 "Found in cache @ $cache/node/$version/$tc" \
        "--path=$cache/node/$version/$tc/bin" "INPUT_NODE-VERSION=$major"
done
for version in $PYTHON_VERSIONS; do
    minor=${version%.*}
    action setup-python-v7 "Python is expected to be installed into $cache" \
        "--output=python-version=$version" "--path=$cache/Python/$version/$tc/bin" \
        "INPUT_PYTHON-VERSION=$minor"
done
for version in $UV_VERSIONS; do
    action setup-uv-v10 "Found uv in tool-cache for $version" \
        "--path=$cache/uv/$version/$uv_tc" "INPUT_VERSION=$version"
done
# The workflows that ask for "latest" get the newest uv of the image, until
# Astral ships a newer one. A FAIL here means: run `ci_runner.py bump uv-latest`.
if [ -n "$UV_LATEST" ]; then
    action setup-uv-v7 "Found uv in tool-cache for $UV_LATEST" "INPUT_VERSION=latest"
    action setup-uv-v10 "Found uv in tool-cache for $UV_LATEST" "INPUT_VERSION=latest"
fi
if [ -n "$UV_PINNED" ] && [ -n "$UV_PYTHON" ]; then
    action setup-uv-v10 "Successfully installed uv version $UV_PINNED" \
        "--env=UV_PYTHON=$UV_PYTHON" "INPUT_VERSION=$UV_PINNED" \
        "INPUT_PYTHON-VERSION=$UV_PYTHON"
fi
action setup-bun-v2 "Using existing Bun installation" "INPUT_BUN-VERSION=$BUN_VERSION"

echo
echo "#### The step guards of the workflows, as the runner user."
group in_container <<'INNER'
set -u
fail=0
pass() { echo "PASS  $1"; }
failed() { echo "FAIL  $1${2:+: $2}"; fail=$((fail + 1)); }
export cache=/opt/hostedtoolcache
case "$(uname -m)" in x86_64) export tc=x64 ;; aarch64) export tc=arm64 ;; esac
guard() {
    local name=$1
    shift
    if bash -c "$*" >/dev/null 2>&1; then pass "$name"
    else failed "$name" "command: $*"; fi
}
# womens-fantasy-sports: five workflows test this before they download.
guard "compose guard (womens-fantasy-sports)" \
    "[ -x ~/.docker/cli-plugins/docker-compose ] && docker compose version | grep -q \"v$COMPOSE_VERSION\""
guard "bats present (Backup Bats)" '[ -x "$HOME/.bats-tools/bats-core/bin/bats" ]'
guard "rclone $RCLONE_PIN (Backup Bats)" \
    "[ -x \"\$HOME/.bats-tools/bin/rclone\" ] && \"\$HOME/.bats-tools/bin/rclone\" version | grep -q \"v$RCLONE_PIN\""
guard "pg_dump 18 or later (Backup Bats)" \
    '[ "$(pg_dump --version | sed -nE "s/^pg_dump \(PostgreSQL\) ([0-9]+).*/\1/p")" -ge 18 ]'
guard "libatomic1 (womens-fantasy-sports)" 'dpkg -s libatomic1 >/dev/null'
node_max=$(printf '%s\n' $NODE_VERSIONS | sort -V | tail -1)
guard "Node $node_max runs (womens-fantasy-sports)" \
    "\"$cache/node/$node_max/$tc/bin/node\" -e \"process.exit(0)\""
# writers-app: RUST_APT_VERIFY, then the verify of the pilot job.
guard "writers-app rust apt" \
    'command -v cc && command -v c++ && command -v pkg-config && command -v java && pkg-config --exists webkit2gtk-4.1 gtk+-3.0 openssl speech-dispatcher'
guard "writers-app pilot apt" \
    'command -v xvfb-run && command -v dbus-launch && pkg-config --exists webkit2gtk-4.1 gtk+-3.0 speech-dispatcher'
# space-game: APT_VERIFY and APT_CLASSIFY_VERIFY.
guard "space-game apt" \
    'command -v cc && command -v pkg-config && command -v curl && pkg-config --exists libudev wayland-client xkbcommon alsa'
guard "space-game classify apt" 'command -v curl && command -v jq'
# yardwhisper: RUST_APT_VERIFY.
guard "yardwhisper rust apt" 'command -v cc && command -v c++'
guard "zstd for nextest archives" 'command -v zstd'
# yardwhisper "deploy" runs `pip install` after actions/setup-python.
for dir in "$cache"/Python/*/"$tc"; do
    guard "pip of $dir" \
        "PATH=$dir/bin:\$PATH; [ \"\$(command -v pip)\" = $dir/bin/pip ] && pip --version | grep -qF $dir/"
done

echo "-- Rust. The setup steps of the workflows must find each toolchain."
export PATH="$HOME/.cargo/bin:$PATH"
rustup_unchanged() {
    local name=$1
    shift
    local log status=0
    log=$(rustup "$@" 2>&1) || status=$?
    if [ "$status" -eq 0 ] && ! grep -qiE "downloading|installing" <<<"$log"; then
        pass "rustup $name is already installed"
    else
        failed "rustup $name is already installed" "status $status, log: $(tr '\n' ' ' <<<"$log")"
    fi
}
IFS=';' read -ra specs <<<"$RUST_SPEC"
for spec in "${specs[@]}"; do
    IFS='|' read -r toolchain components targets <<<"$spec"
    [ -z "$toolchain" ] && continue
    args=(toolchain install "$toolchain" --profile minimal --no-self-update --force-non-host)
    IFS=',' read -ra parts <<<"$components"
    for component in "${parts[@]}"; do
        [ -n "$component" ] && args+=(--component "$component")
    done
    rustup_unchanged "$toolchain" "${args[@]}"
    IFS=',' read -ra parts <<<"$targets"
    for target in "${parts[@]}"; do
        [ -z "$target" ] && continue
        arch_name=${target%%:*}
        if [ "$arch_name" != "$target" ]; then
            [ "$arch_name" = "$(dpkg --print-architecture)" ] || continue
            target=${target#*:}
        fi
        rustup_unchanged "target $target ($toolchain)" \
            target add --toolchain "$toolchain" "$target"
    done
done
# A workflow that runs `rustup toolchain install` reads rust-toolchain.toml.
if [ -n "$RUST_FILE_CHANNEL" ]; then
    dir=$(mktemp -d)
    printf '[toolchain]\nchannel = "%s"\ncomponents = ["rustfmt", "clippy"]\n' \
        "$RUST_FILE_CHANNEL" > "$dir/rust-toolchain.toml"
    log=$(cd "$dir" && rustup toolchain install --no-self-update 2>&1 && rustc -vV)
    if [ $? -eq 0 ] && grep -q "release: $RUST_FILE_CHANNEL" <<<"$log" \
        && ! grep -qi "downloading" <<<"$log"; then
        pass "rustup reads rust-toolchain.toml"
    else
        failed "rustup reads rust-toolchain.toml" "$(tr '\n' ' ' <<<"$log")"
    fi
fi
if [ "$(uname -m)" = x86_64 ]; then
    command -v musl-gcc >/dev/null && pass "musl-gcc" || failed "musl-gcc"
fi

echo "-- Playwright. The install step must find the browsers."
export PATH="$cache/node/$PLAYWRIGHT_NODE_VERSION/$tc/bin:$PATH"
log=$(cd "$(mktemp -d)" && npx --yes playwright@$PLAYWRIGHT_VERSION install chromium 2>&1)
if [ $? -eq 0 ] && ! grep -q "downloaded to" <<<"$log"; then
    pass "playwright $PLAYWRIGHT_VERSION chromium is already installed"
else
    failed "playwright $PLAYWRIGHT_VERSION chromium is already installed" \
        "$(tr '\n' ' ' <<<"$log" | cut -c1-300)"
fi
echo "runner checks failed: $fail"
exit "$fail"
INNER

echo
echo "#### The steps that run as root."
group in_container root <<'INNER'
set -u
fail=0
pass() { echo "PASS  $1"; }
failed() { echo "FAIL  $1${2:+: $2}"; fail=$((fail + 1)); }
case "$(uname -m)" in x86_64) tc=x64 ;; aarch64) tc=arm64 ;; esac

# yardwhisper E2E jobs on a warm cache: `npx playwright install-deps chromium`.
node_bin="/opt/hostedtoolcache/node/$PLAYWRIGHT_NODE_VERSION/$tc/bin"
status=0
log=$(PATH="$node_bin:$PATH" npx --yes playwright@$PLAYWRIGHT_VERSION install-deps chromium 2>&1) || status=$?
if [ "$status" -eq 0 ] && grep -q "0 newly installed" <<<"$log"; then
    pass "playwright install-deps installs nothing"
else
    failed "playwright install-deps installs nothing" \
        "$(grep -E "newly installed|upgraded,|^E:" <<<"$log" | tr '\n' ' ')"
fi
rm -rf /root/.npm

# No vendor source stays in the image. A job that runs apt-get update reaches
# Ubuntu only, so an outage of a vendor cannot fail that job.
if ! grep -rqE "postgresql|microsoft" /etc/apt/sources.list.d/; then
    pass "no vendor apt source in the image"
else
    failed "no vendor apt source in the image" "$(grep -lE "postgresql|microsoft" /etc/apt/sources.list.d/* | tr '\n' ' ')"
fi
if [ "$(uname -m)" = x86_64 ]; then
    command -v pwsh >/dev/null && pass "pwsh (writers-app pandoc-validation)" || failed "pwsh"
fi
echo "root checks failed: $fail"
exit "$fail"
INNER

echo
if [ "$bad_groups" -eq 0 ]; then
    echo "verify.sh: all checks passed for $image ($platform)"
else
    echo "verify.sh: $bad_groups group(s) with failed checks for $image ($platform)" >&2
    exit 1
fi
