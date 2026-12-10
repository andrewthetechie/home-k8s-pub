# ci_runner

`ci_runner` is the GitHub Actions runner image of the homelab ARC scale sets.
It is the image that the scale sets run today, with the CI toolchains of six
repositories already installed. A job of those repositories then finds its
tools on the runner. It does not download and install them in each job.

Base: `ghcr.io/falcondev-oss/actions-runner:2.338.2`. That is the image in
`nauvoo-v2/manifests/infra/actions-runner/values*.yaml`.

## Files

| File | Purpose |
|---|---|
| `requirements.ini` | Each requirement, its version and its install path. Edit this file. |
| `checksums.json` | The sha256 of each artifact, for each architecture. `ci_runner.py lock` writes it. |
| `ci_runner.py` | Locks, bumps, checks, installs and verifies the requirements. |
| `refresh.py` | Reads the repositories, reports the drift from the image, applies it, builds, publishes and tags the scale sets. |
| `Dockerfile` | One layer for each install step. The layer names are in `requirements.ini`. |
| `verify.sh` | Runs the real setup actions and the step guards of the workflows in the built image. It reads the versions from `requirements.ini`. |

## Bump a version

1. Run `python3 ci_runner.py bump NAME`. `NAME` is a section name of
   `requirements.ini`, for example `gh` or `cargo-nextest`. For a series, add
   the series: `bump node.22` or `bump python.3.13`.
2. Build the image. Run `./verify.sh` against it.

`bump` finds the newest release, changes `requirements.ini` and writes
`checksums.json`. It keeps each comment of `requirements.ini`.

To set a version that is not the newest one, add `--to VERSION`, for example
`bump bun --to 1.4.3`.

`bump --all` bumps each requirement that follows upstream.

You can also change the version in `requirements.ini` by hand. Then run
`python3 ci_runner.py lock` before you build.

## Add a requirement

Add a key or a section to `requirements.ini`. The header of the file lists the
keys. The install needs no change of `Dockerfile` when the entry uses the
`layer` of an existing step.

An apt package:

```ini
[apt]
packages =
    ripgrep
```

A Node.js, Python or uv version:

```ini
[toolcache:node]
versions = 20.20.2 22.23.5 26.13.1 24.0.0
```

A tool for the runner tool cache. The setup actions look there first:

```ini
[toolcache:go]
layer = go
dir = go
versions = 1.27.4
# Go spells amd64 without a hyphen and arm64 with one.
url-amd64 = https://go.dev/dl/go{version}.linux-amd64.tar.gz
url-arm64 = https://go.dev/dl/go{version}.linux-arm64.tar.gz
checksum-amd64 = https://go.dev/dl/go{version}.linux-amd64.tar.gz.sha256
checksum-arm64 = https://go.dev/dl/go{version}.linux-arm64.tar.gz.sha256
strip = 1
update = text:https://go.dev/VERSION?m=text
version_cmd = {dir}/bin/go version
```

`actions/setup-go` reads the tool cache in the same way as `setup-node`.

A prebuilt binary for `~/.cargo/bin`:

```ini
[cargo-tool:cargo-mutants]
layer = cargo-tools
version = 25.1.0
url = https://github.com/sourcefrog/cargo-mutants/releases/download/v{version}/cargo-mutants-{triple}.tar.gz
triple-amd64 = x86_64-unknown-linux-gnu
arches = amd64
update = github:sourcefrog/cargo-mutants
# Some cargo tools accept --version only as a cargo subcommand.
version_cmd = cargo mutants --version
```

Any other file:

```ini
[bin:actionlint]
layer = system-tools
version = 1.7.12
url = https://github.com/rhysd/actionlint/releases/download/v{version}/actionlint_{version}_linux_{go_arch}.tar.gz
checksum = https://github.com/rhysd/actionlint/releases/download/v{version}/actionlint_{version}_checksums.txt
member = actionlint
dest = /usr/local/bin/actionlint
update = github:rhysd/actionlint
```

Each example above passed `lock` and `install` on a real image.

Then run `python3 ci_runner.py lock` and build.

## Refresh the image from the repositories

```sh
python3 refresh.py detect      # report the drift, change nothing
python3 refresh.py apply       # write the drift to requirements.ini, then lock
python3 refresh.py all         # detect, apply, lock, build, verify, publish, tag
```

`refresh.py` reads the pins of the repositories in `[repos]`: the
`rust-toolchain.toml`, `.nvmrc`, `.python-version`, `pyproject.toml` and
`package-lock.json` files, and the workflow steps that name a version. It
compares them with `requirements.ini` and reports each difference. `apply`
writes the differences to `requirements.ini` with the comments kept, and
locks `checksums.json`.

`all` builds the image for linux/amd64 and runs `verify.sh`, commits
`requirements.ini` and `checksums.json`, and pushes `master`. The
`sync_to_pub` workflow copies `custom_images/` to `home-k8s-pub`, whose
`build_docker_images.yml` builds the image. `all` then waits for that public
build and moves the four ARC scale sets to its image tag.

Useful options:

- `--prune` removes each version, toolchain and tool that no repository
  needs. Apt packages are kept, because one package can need another.
- `--only REPO` considers one repository. Repeat it for more.
- `--dry-run` shows the changes without writing them.
- `--bump-upstream` also runs `ci_runner.py bump --all` before the lock.
- `--no-build`, `--no-publish` and `--no-tag` stop the cycle after the step
  before them.

A conflict is a value that two repositories pin differently, for example
Docker Compose `v2.29.7` in womens-fantasy-sports and `v5.8.1` in yardwhisper.
The image keeps the value that a repository still pins, so a workflow that
downloads its own copy is not slowed down. The report shows the other value.

## Find what is stale

```sh
python3 ci_runner.py check
```

The first part shows each pin next to the newest upstream release. The second
part reads the workflows of the repositories in `[repos]`. It shows each pin
of a repository next to the image. `MISSING` shows a pin that the image does
not have, for example a new `rust-toolchain.toml` of a repository.

The reader of the second part uses patterns, not a YAML parser. Read the
result as a report.

## Build and verify

`lock` and `bump` need Python 3.8 or later, `curl` and network access. They
need no Python package.

```sh
python3 ci_runner.py lock
docker buildx build --platform linux/amd64 --load -t ci_runner:test .
./verify.sh ci_runner:test
```

The last step of the build is `ci_runner.py verify`. It stops the build when
a tool is missing or has the wrong version. `./verify.sh` verifies the image
a second time, with other means. It runs `actions/setup-node`,
`actions/setup-python`, `astral-sh/setup-uv` and `oven-sh/setup-bun`, each in
a new container and at the tag that the workflows use. It also runs the step
guards of the workflows.

Both commands work in a running container of the image:
`python3 /usr/local/share/ci_runner/ci_runner.py list` and
`python3 /usr/local/share/ci_runner/ci_runner.py verify`.

## How the workflows find the tools

- **Node.js, Python, uv.** They are in the runner tool cache,
  `$RUNNER_TOOL_CACHE/<tool>/<version>/<arch>`. The `Dockerfile` sets
  `RUNNER_TOOL_CACHE` to `/opt/hostedtoolcache`. The default location is
  `/home/runner/_work/_tool`. The pods hide that directory under an
  `emptyDir` volume. The setup actions look in the tool cache before they
  download a tool.
- **Rust.** `rustup` is in `~/.cargo/bin`, and `PATH` includes that
  directory. `rustup` reports each toolchain as installed.
- **Bun.** `oven-sh/setup-bun` uses `~/.bun/bin/bun` when its version is the
  version of the workflow.
- **Docker Compose.** `~/.docker/cli-plugins/docker-compose` is a regular
  file of the runner user. The womens-fantasy-sports workflows test this path
  for `v2.29.7`.
- **apt.** The image has each package of each workflow. The install removes
  the vendor repositories of PostgreSQL and Microsoft after it uses them. A
  job that runs `apt-get update` then reaches Ubuntu only.

## What the build does not pin

- **apt packages.** They come from the Ubuntu repositories of the day.
- **The `stable` Rust toolchain.** It is a channel. `rustup` updates it in a
  job when a new stable release ships.
- **The Playwright browsers.** The version of Playwright selects them. The
  browser download has no checksum in this repository.
- **pip.** `setup.sh` of each Python archive installs the newest pip, as
  `actions/setup-python` does.

## Publish

A push to `master` of home-k8s copies `custom_images/` to the
`home-k8s-pub` repository (`.github/workflows/sync_to_pub.yaml`). The
`build_docker_images.yml` workflow of that repository then builds each
directory for `linux/amd64,linux/arm64` on a GitHub-hosted `ubuntu-latest`
runner. It pushes `ghcr.io/andrewthetechie/home-k8s-pub/<directory>`.

This image is large for that job:

- The root filesystem is about 9 GB for each architecture. The job holds both
  architectures in the BuildKit cache at the same time.
- A standard GitHub-hosted runner guarantees 14 GB of free disk space.
- The job exports the layer cache to the GitHub Actions cache. That cache
  accepts 10 GB per repository.
- The matrix of the job stops the builds of the other images when one image
  fails.

To build and push from a workstation instead (one architecture takes 3 to 7
minutes on an Apple M4):

```sh
docker buildx build --platform linux/amd64 --load -t IMAGE .
./verify.sh IMAGE
docker push IMAGE
```

All nodes of the cluster are amd64. The Dockerfile also builds for arm64.

## Use the image in the cluster

The four scale sets of `nauvoo-v2/manifests/infra/actions-runner/` run this
image. Each file (`values.yaml`, `values-womens-fantasy-sports.yaml`,
`values-writers-app.yaml`, `values-space-game.yaml`) sets the same tag in the
`runner` container and, where the scale set has dind, in the
`init-dind-externals` init container. The image keeps
`/home/runner/externals`, so the init container can use the same tag.

Bump all four files together. The tag is a commit sha, so a new image needs
seven line changes in four files.

A log line `Found in cache @ /opt/hostedtoolcache/...` of a job shows that
the job uses the tools of the image.

## Follow-ups in the repositories

The image makes some steps of the workflows redundant. Each change is in a
repository of the workflow, not in this image:

- `taiki-e/install-action` downloads its tool in each run. The image copy of
  `just`, `cargo-nextest` and the other cargo tools stays unused until the
  workflow skips that step. An `if:` expression cannot run a command, so test
  for the tool in a step before it:

  ```yaml
  - id: just
    run: if command -v just; then echo "found=true" >> "$GITHUB_OUTPUT"; fi
  - uses: taiki-e/install-action@v2
    if: steps.just.outputs.found != 'true'
    with:
      tool: just
  ```

  Test the version too when the workflow needs one, because the image has one
  version of each tool.
- The `setup-rust` composite actions of writers-app, yardwhisper and
  space-game cache `~/.rustup`. The toolchains are in the image now, so the
  cache costs time and brings nothing. On a cache miss, the save step now
  uploads all four toolchains (about 3 GB).
- The `setup-node` composite action of writers-app caches
  `${{ runner.tool_cache }}/node`. That directory now holds the three Node.js
  versions of the image (about 600 MB), so the cache costs time too.
- The steps that download Docker Compose, yq and gh can test for the tool
  first.

## What the image does not have

- **`cargo install` of a source build.** The workflows install
  `cargo-audit`, `sea-orm-cli`, `tauri-cli` and `tauri-pilot-cli` from source.
  They cache the binary with `actions/cache`. The image cannot stop that
  step, because the step runs when the cache misses. It does not test for the
  binary.
- **Tools that a step downloads in each run.** `taiki-e/install-action`
  downloads its tools in each run. It does not test for a tool that is
  present. `peaceiris/actions-hugo` does the same for Hugo. The image has
  `just`, `cargo-nextest`, `cargo-deny`, `sccache`, `taplo` and `typos` for
  the steps that do not call `install-action`.
- **actionlint and lychee.** space-game and yardwhisper download them with
  `curl` in a step.
- **The Android SDK and JDK 17.** Only the manual `app-android` job of
  yardwhisper uses them. They add more than 1 GB to an image that each job of
  each repository pulls.
- **Playwright 1.65 of flakeradar and the PostgreSQL 17 server.** flakeradar
  runs on GitHub-hosted runners today. The image has the Playwright version
  of yardwhisper.
