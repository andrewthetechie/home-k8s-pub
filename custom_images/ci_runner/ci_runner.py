#!/usr/bin/env python3
"""Lock, bump, check, install and verify the requirements of the ci_runner image.

Workstation commands. They need Python 3.8 or later, curl and network access.
  lock                       Resolve every artifact for both architectures.
                             Write checksums.json.
  bump NAME[.SERIES] [--to VERSION]
                             Set one requirement to its newest version, then
                             lock it.
  bump --all                 Bump every requirement that follows upstream,
                             then lock.
  check                      Show stale pins. Show pins that differ from the
                             workflows of the repositories.
  list                       Show the requirements.

Image build commands. The Dockerfile calls them.
  install LAYER [LAYER ...]  Install each entry that has `layer = LAYER`.
  verify                     Check the installed tools against requirements.ini.
"""

from __future__ import annotations

import argparse
import configparser
import contextlib
import gzip
import hashlib
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
REQUIREMENTS = HERE / "requirements.ini"
CHECKSUMS = HERE / "checksums.json"

ARCHES = ("amd64", "arm64")
TOOL_KINDS = ("toolcache", "cargo-tool", "bin")
VENDOR_KIND = "apt-vendor"

RUNNER = "runner"
RUNNER_HOME = "/home/runner"
TOOL_CACHE = os.environ.get("RUNNER_TOOL_CACHE", "/opt/hostedtoolcache")
USER_AGENT = "ci_runner"

PYTHON_MANIFEST = "https://raw.githubusercontent.com/actions/python-versions/main/versions-manifest.json"
NODE_INDEX = "https://nodejs.org/dist/index.json"
UV_VERSIONS = "https://raw.githubusercontent.com/astral-sh/versions/main/v1/uv.ndjson"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def run(cmd, **kwargs):
    """Run a command. A failure stops the program."""
    print("+ " + " ".join(str(part) for part in cmd), flush=True)
    return subprocess.run([str(part) for part in cmd], check=True, **kwargs)


def output(cmd, env=None):
    """Return the standard output of a command."""
    return subprocess.run(
        [str(part) for part in cmd], check=True, text=True, stdout=subprocess.PIPE, env=env
    ).stdout


def http_get(url):
    """Return the text of a URL."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read().decode("utf-8")


def download(url, dest):
    """Download a file with curl."""
    run(["curl", "-fsSL", "--retry", "5", "--retry-delay", "2", "--retry-all-errors",
         "-o", dest, url])


def sha256_of(path):
    """Return the sha256 of a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def semver_key(version):
    """Sort key of a version. A version with more numbers sorts higher."""
    numbers = [int(part) for part in re.findall(r"\d+", version)[:4]]
    return tuple(numbers + [0] * (4 - len(numbers)))


def is_release(version):
    """True when a version has no pre-release or build part."""
    return re.fullmatch(r"\d+(\.\d+){0,3}", version) is not None


def series_of(version, series):
    """The part of a version that a series keeps: the major or the minor."""
    parts = version.split(".")
    if series == "major":
        return parts[0]
    if series == "minor":
        return ".".join(parts[:2])
    return ""


class Tokens(dict):
    """Format tokens. An unknown token is an error, not an empty string."""

    def __missing__(self, key):
        raise KeyError("unknown placeholder {%s}" % key)


def arch_tokens(arch):
    """The name of one architecture. Each upstream spells it differently."""
    uname = {"amd64": "x86_64", "arm64": "aarch64"}[arch]
    return {
        "arch": arch,
        "dpkg_arch": arch,
        "node_arch": {"amd64": "x64", "arm64": "arm64"}[arch],
        "tc_arch": {"amd64": "x64", "arm64": "arm64"}[arch],
        "go_arch": arch,
        "bun_arch": {"amd64": "x64", "arm64": "aarch64"}[arch],
        "uname_arch": uname,
        "gnu_triple": uname + "-unknown-linux-gnu",
        "musl_triple": uname + "-unknown-linux-musl",
    }


def entry_triple(options, arch):
    """The `{triple}` of an entry for one architecture."""
    return options.get("triple-" + arch) or arch_tokens(arch)["musl_triple"]


def render(template, arch, options=None, **values):
    """Fill the placeholders of a template."""
    tokens = Tokens(arch_tokens(arch))
    if options is not None:
        tokens["triple"] = entry_triple(options, arch)
    tokens.update(values)
    tokens.setdefault("triple", tokens["musl_triple"])
    return template.format_map(tokens)


def current_arch():
    """The architecture of the machine that runs the install."""
    try:
        arch = output(["dpkg", "--print-architecture"]).strip()
    except (OSError, subprocess.CalledProcessError):
        arch = {"x86_64": "amd64", "aarch64": "arm64"}[output(["uname", "-m"]).strip()]
    if arch not in ARCHES:
        raise SystemExit("ci_runner: architecture %s is not supported" % arch)
    return arch


def os_codename():
    """The Ubuntu codename, for example noble."""
    with open("/etc/os-release", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("VERSION_CODENAME="):
                return line.split("=", 1)[1].strip().strip('"')
    raise SystemExit("ci_runner: /etc/os-release has no VERSION_CODENAME")


def require_user(user):
    if pwd.getpwuid(os.getuid()).pw_name != user:
        raise SystemExit(
            "ci_runner: this layer installs as user %s. It runs as %s."
            % (user, pwd.getpwuid(os.getuid()).pw_name)
        )


def use_runner_home():
    """Point HOME and PATH at the home directory of the runner user."""
    os.environ["HOME"] = RUNNER_HOME
    cargo_bin = RUNNER_HOME + "/.cargo/bin"
    if cargo_bin not in os.environ.get("PATH", "").split(":"):
        os.environ["PATH"] = cargo_bin + ":" + os.environ.get("PATH", "")


# ---------------------------------------------------------------------------
# requirements.ini
# ---------------------------------------------------------------------------


def load_requirements(path=REQUIREMENTS):
    """Read requirements.ini."""
    parser = configparser.ConfigParser(
        interpolation=None, delimiters=("=",), comment_prefixes=("#", ";")
    )
    parser.optionxform = str
    with open(path, encoding="utf-8") as handle:
        parser.read_file(handle)
    return parser


def tool_entries(parser):
    """Yield (kind, name, options) for each tool section, in file order.

    The title of a tool section is `kind:name`, for example `[bin:gh]`.
    """
    for section in parser.sections():
        kind, sep, name = section.partition(":")
        if sep and kind in TOOL_KINDS + (VENDOR_KIND,):
            yield kind, name, parser[section]


def entry_versions(options, name):
    versions = options.get("versions", "").split()
    if not versions and options.get("version"):
        versions = [options["version"]]
    if not versions:
        raise SystemExit("ci_runner: %s has no version. Add `version` or `versions`." % name)
    return versions


def artifact_entries(parser):
    """Yield (name, options, versions) for each entry that downloads a file."""
    for kind, name, options in tool_entries(parser):
        if kind != VENDOR_KIND:
            yield name, options, entry_versions(options, name)
    if parser.has_section("rust") and parser["rust"].get("rustup"):
        yield "rustup", rust_options(parser["rust"]), [parser["rust"]["rustup"]]


def rust_options(section):
    """The rustup download in the form of an artifact entry."""
    return {
        "url": section.get("rustup_url", ""),
        "checksum": section.get("rustup_checksum", ""),
        "checksum_format": section.get("rustup_checksum_format", "sha256sum"),
        "arches": section.get("rustup_arches", ""),
        "update": section.get("rustup_update", "exact"),
        "series": "",
    }


def artifact_arches(options):
    return options.get("arches", "").split() or list(ARCHES)


def artifact_url(name, options, version, arch, tag=None):
    """The download URL of an artifact. `url-ARCH` replaces `url` for ARCH."""
    template = options.get("url-" + arch) or options["url"]
    values = {"version": version}
    if "{tag}" in template:
        if not tag:
            raise SystemExit("ci_runner: no release tag for %s %s" % (name, version))
        values["tag"] = tag
    return render(template, arch, options, **values)


_manifest_cache = None


def python_manifest():
    global _manifest_cache
    if _manifest_cache is None:
        _manifest_cache = json.loads(http_get(PYTHON_MANIFEST))
    return _manifest_cache


def python_release_tag(version):
    """The tag of the actions/python-versions release that has a version."""
    for release in python_manifest():
        if release["version"] == version:
            return release["release_url"].rstrip("/").rsplit("/", 1)[-1]
    raise SystemExit("ci_runner: actions/python-versions has no release for %s" % version)


def release_tag(options, version):
    templates = [options.get("url-" + arch) or options["url"] for arch in artifact_arches(options)]
    return python_release_tag(version) if any("{tag}" in item for item in templates) else None


# ---------------------------------------------------------------------------
# lock
# ---------------------------------------------------------------------------


def vendor_digest(options, version, arch, url):
    """The sha256 that the vendor publishes for an artifact.

    None when the entry names no checksum file. A named checksum file that does
    not give a sha256 for the artifact stops the program.
    """
    template = options.get("checksum-" + arch) or options.get("checksum")
    if not template:
        return None
    source = render(template, arch, options, version=version)
    text = http_get(source)
    file_name = url.rsplit("/", 1)[-1]
    if options.get("checksum_format", "sha256sum") == "ndjson":
        for line in text.splitlines():
            if line.strip():
                for artifact in json.loads(line).get("artifacts", []):
                    if artifact.get("url") == url and artifact.get("sha256"):
                        return artifact["sha256"].lower()
    else:
        words = text.split()
        # Some vendors publish the digest alone, without a file name.
        if len(words) == 1 and re.fullmatch(r"[0-9a-fA-F]{64}", words[0]):
            return words[0].lower()
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and os.path.basename(parts[1].lstrip("*")) == file_name:
                return parts[0].lower()
    raise SystemExit("ci_runner: %s has no sha256 for %s" % (source, file_name))


def pinned_digest(url, options, version, arch, cache):
    """Download an artifact, compare it with the vendor digest, return sha256."""
    if url in cache:
        return cache[url]
    folder = Path(tempfile.mkdtemp(prefix="ci-runner-lock-"))
    try:
        tmp = folder / url.rsplit("/", 1)[-1]
        download(url, tmp)
        digest = sha256_of(tmp)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    published = vendor_digest(options, version, arch, url)
    if published and published != digest:
        raise SystemExit(
            "ci_runner: sha256 of %s is %s. The vendor publishes %s." % (url, digest, published)
        )
    cache[url] = digest
    return digest


def load_checksums():
    try:
        return json.loads(CHECKSUMS.read_text())
    except (OSError, ValueError):
        return {}


def lock(only=None, force=False):
    """Write checksums.json. An artifact with an unchanged URL keeps its record."""
    parser = load_requirements()
    old = load_checksums()
    new = {}
    cache = {}
    for name, options, versions in artifact_entries(parser):
        if only and name not in only:
            if name in old:
                new[name] = old[name]
            continue
        for version in versions:
            tag = release_tag(options, version)
            record = {"tag": tag} if tag else {}
            for arch in artifact_arches(options):
                url = artifact_url(name, options, version, arch, tag)
                known = old.get(name, {}).get(version, {}).get(arch)
                if known and known.get("url") == url and not force:
                    record[arch] = known
                    print("kept    %-22s %-22s %s" % (name, version, arch))
                    continue
                digest = pinned_digest(url, options, version, arch, cache)
                record[arch] = {"url": url, "sha256": digest}
                print("locked  %-22s %-22s %s %s" % (name, version, arch, digest[:16]))
            new.setdefault(name, {})[version] = record
    CHECKSUMS.write_text(json.dumps(new, indent=2, sort_keys=True) + "\n")


@contextlib.contextmanager
def fetch(checksums, name, version, arch):
    """Download an artifact that checksums.json knows. Verify it. Remove it after."""
    record = checksums.get(name, {}).get(version, {}).get(arch)
    if not record:
        raise SystemExit(
            "ci_runner: checksums.json has no %s %s %s. Run `ci_runner.py lock`."
            % (name, version, arch)
        )
    folder = Path(tempfile.mkdtemp(prefix="ci-runner-"))
    try:
        archive = folder / record["url"].rsplit("/", 1)[-1]
        download(record["url"], archive)
        digest = sha256_of(archive)
        if digest != record["sha256"]:
            raise SystemExit(
                "ci_runner: sha256 of %s is %s. checksums.json has %s."
                % (record["url"], digest, record["sha256"])
            )
        yield archive
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# ---------------------------------------------------------------------------
# Upstream versions, for bump and check
# ---------------------------------------------------------------------------


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def github_latest_tag(repo):
    """The tag of the latest GitHub release. No API token is necessary."""
    request = urllib.request.Request(
        "https://github.com/%s/releases/latest" % repo, headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=60) as response:
            location = response.geturl()
    except urllib.error.HTTPError as error:
        if error.code not in (301, 302, 303, 307, 308):
            raise
        location = error.headers["Location"]
    return location.rstrip("/").rsplit("/", 1)[-1]


def upstream_versions(spec):
    """The versions that upstream publishes, newest first when upstream orders them."""
    if spec == "node-index":
        return [entry["version"].lstrip("v") for entry in json.loads(http_get(NODE_INDEX))]
    if spec == "python-manifest":
        return [entry["version"] for entry in python_manifest() if entry.get("stable", True)]
    if spec == "uv-ndjson":
        lines = http_get(UV_VERSIONS).splitlines()
        return [json.loads(line)["version"] for line in lines if line.strip()]
    if spec.startswith("github:"):
        tag = github_latest_tag(spec[len("github:"):])
        found = re.search(r"\d+\.\d+\.\d+", tag)
        return [found.group(0) if found else tag.lstrip("v")]
    if spec.startswith("text:"):
        return re.findall(r"\d+\.\d+\.\d+", http_get(spec[len("text:"):]))
    if spec.startswith("regex:"):
        pattern, url = spec[len("regex:"):].split(":", 1)
        return re.findall(pattern, http_get(url))
    raise SystemExit("ci_runner: unknown update source %s" % spec)


def follows_upstream(options):
    return options.get("update", "exact") != "exact"


def newest(options, current):
    """The newest upstream version in the series of a pin. None for an exact pin."""
    if not follows_upstream(options):
        return None
    series = options.get("series", "")
    keep = series_of(current, series)
    candidates = [
        version for version in upstream_versions(options["update"])
        if is_release(version) and (not series or series_of(version, series) == keep)
    ]
    return max(candidates, key=semver_key) if candidates else None


def newest_or_none(options, current):
    """`newest`, but an upstream that cannot be read gives None and a note."""
    try:
        return newest(options, current)
    except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError) as error:
        print("note: cannot read %s: %s" % (options.get("update"), error))
        return None


def set_version_in_file(name, old, new):
    """Change one version in requirements.ini. All other text stays as it is."""
    lines = REQUIREMENTS.read_text().split("\n")
    start = None
    for index, line in enumerate(lines):
        text = line.strip()
        if text.startswith("[") and text.endswith("]"):
            title = text[1:-1]
            kind, _, ident = title.partition(":")
            if ident == name or title == name or (title == "rust" and name == "rustup"):
                start = index
                break
    if start is None:
        raise SystemExit("ci_runner: requirements.ini has no section for %s" % name)
    pattern = re.compile(r"(?<![\w.])%s(?![\w.])" % re.escape(old))
    for index in range(start + 1, len(lines)):
        line = lines[index]
        text = line.strip()
        if text.startswith("["):
            break
        key = text.split("=", 1)[0].strip() if "=" in text else ""
        is_value_line = key in ("version", "versions", "rustup")
        is_continuation = line.startswith((" ", "\t"))
        if (is_value_line or is_continuation) and pattern.search(line):
            lines[index] = pattern.sub(new, line, count=1)
            REQUIREMENTS.write_text("\n".join(lines))
            return
    raise SystemExit("ci_runner: requirements.ini has no version %s for %s" % (old, name))


def cmd_bump(args):
    parser = load_requirements()
    selected = set(args.names)
    changed = set()
    matched = 0
    for name, options, versions in artifact_entries(parser):
        series = options.get("series", "")
        for old in versions:
            label = "%s.%s" % (name, series_of(old, series)) if series else name
            if args.all:
                if not follows_upstream(options):
                    continue
            elif label in selected or (name in selected and len(versions) == 1):
                pass
            else:
                continue
            matched += 1
            if not args.to and not follows_upstream(options):
                print("exact   %-24s %s is an exact pin. Use --to VERSION." % (label, old))
                continue
            new = args.to or newest_or_none(options, old)
            if not new:
                print("none    %-24s %s has no newer release upstream" % (label, old))
                continue
            if new == old:
                print("current %-24s %s" % (label, old))
                continue
            set_version_in_file(name, old, new)
            print("bumped  %-24s %s -> %s" % (label, old, new))
            changed.add(name)
    if selected and not matched:
        raise SystemExit("ci_runner: no requirement matches %s. A series needs NAME.SERIES." % ", ".join(sorted(selected)))
    if changed:
        lock(only=changed)


# ---------------------------------------------------------------------------
# check: stale pins, and drift from the repositories
# ---------------------------------------------------------------------------


def read_repos(parser):
    """(name, Path) of each repository that is on this machine."""
    repos = []
    if parser.has_section("repos"):
        for name, relative in parser.items("repos"):
            if name == "github_hosted":
                continue
            path = (HERE / relative).resolve()
            if (path / ".github").is_dir():
                repos.append((name, path))
            else:
                print("note: repository %s is not at %s. Skipped." % (name, path))
    return repos


PIN_FILES = {
    "rust-toolchain.toml": ("rust toolchain", r'channel\s*=\s*"([^"]+)"'),
    ".python-version": ("python", r"(\d+\.\d+)"),
    ".nvmrc": ("node", r"(\d+)"),
    "package.json": ("node", r'"node"\s*:\s*"[^\d]*(\d+)'),
    "pyproject.toml": ("python", r'requires-python\s*=\s*"[>=]+\s*(\d+\.\d+)'),
    "backend/pyproject.toml": ("python", r'requires-python\s*=\s*"[>=]+\s*(\d+\.\d+)'),
    "package-lock.json": ("playwright", r'"node_modules/@playwright/test"\s*:\s*\{[^}]*?"version"\s*:\s*"([^"]+)"'),
    "frontend/package-lock.json": ("playwright", r'"node_modules/@playwright/test"\s*:\s*\{[^}]*?"version"\s*:\s*"([^"]+)"'),
}

# A pin in the `run:` text of a workflow: (requirement, pattern).
RUN_PATTERNS = (
    ("docker compose", r"COMPOSE_VERSION=(v[\d.]+)"),
    ("yq", r"mikefarah/yq/releases/download/(v[\d.]+)/"),
    ("gh", r"GH_CLI_VERSION=([\d.]+)"),
    ("bats-core", r"bats-core/archive/refs/tags/(v\d+\.\d+\.\d+)"),
    ("rclone", r"rclone-(v[\d.]+)-linux"),
)
# The image key of each [bin:NAME] that the repositories pin. A [bin] with
# another name is not a pin of a repository.
BIN_PINS = ("bun", "docker-compose", "yq", "gh", "bats-core", "rclone")


def input_default(text, input_name):
    """The default of an input in a composite action file."""
    lines = text.split("\n")
    for index, line in enumerate(lines):
        match = re.match(r"^(\s*)%s:\s*$" % re.escape(input_name), line)
        if not match:
            continue
        indent = len(match.group(1))
        for follow in lines[index + 1:]:
            if follow.strip() and len(follow) - len(follow.lstrip(" ")) <= indent:
                break
            value = re.match(r"^\s*default:\s*\"?([^\"\s#]+)", follow)
            if value:
                return value.group(1)
    return None


def step_blocks(text, action):
    """The lines of each step that uses one action, after its `uses:` line.

    A step starts with `- uses:` or with `- name:` and `uses:` on the next line.
    The lines of the step have more indentation than the `-` of the step.
    """
    blocks = []
    pattern = re.compile(r"^(?P<indent>[ \t]*)(?P<dash>-)?\s*uses:\s*%s@[^\n]*\n" % re.escape(action), re.M)
    for match in pattern.finditer(text):
        # With `- uses:` the dash starts the step. Otherwise `uses:` is two
        # columns to the right of the dash of its step.
        step_indent = len(match.group("indent")) - (0 if match.group("dash") else 2)
        lines = []
        for line in text[match.end():].split("\n"):
            if line.strip() and len(line) - len(line.lstrip(" ")) <= step_indent:
                break
            lines.append(line)
        blocks.append("\n".join(lines))
    return blocks


def with_options(block):
    """The options of the `with:` part of a step block."""
    options = {}
    in_with = False
    for line in block.split("\n"):
        match = re.match(r"^\s+([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip().strip("\"").strip("'")
        if key == "with":
            in_with = True
        elif in_with and value:
            options[key] = value
    return options


def add_usage(usage, kind, value, repo):
    """Note that a repository pins a value. Most pins drop a leading v."""
    if kind not in ("uv", "rust toolchain"):
        value = value.lstrip("v")
    usage[kind][value].add(repo)


def collect_usage(repos):
    """What the repositories pin: {kind: {value: set(repositories)}}.

    The reader uses patterns, not a YAML parser. The result is a report for a
    person, not a proof.
    """
    usage = defaultdict(lambda: defaultdict(set))
    for repo, path in repos:
        files = [p for p in (path / ".github").rglob("*") if p.suffix in (".yml", ".yaml")]
        files += [path / name for name in PIN_FILES if (path / name).is_file()]
        for file in files:
            try:
                text = file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            relative = file.relative_to(path).as_posix()
            if relative not in PIN_FILES:
                if "dtolnay/rust-toolchain@stable" in text:
                    add_usage(usage, "rust toolchain", "stable", repo)
                for value in re.findall(r"COVERAGE_TOOLCHAIN:\s*([A-Za-z0-9._-]+)", text):
                    add_usage(usage, "rust toolchain", value, repo)
                for value in re.findall(r"rustup target add\s+([A-Za-z0-9_-]+)", text):
                    add_usage(usage, "rust target", value, repo)
                for block in step_blocks(text, "actions/setup-node"):
                    value = with_options(block).get("node-version", "")
                    if value.isdigit():
                        add_usage(usage, "node", value, repo)
                if "runs:" in text:
                    value = input_default(text, "node-version")
                    if value and str(value).isdigit():
                        add_usage(usage, "node", str(value), repo)
                for block in step_blocks(text, "actions/setup-python"):
                    value = with_options(block).get("python-version", "")
                    if re.fullmatch(r"\d+\.\d+", value):
                        add_usage(usage, "python", value, repo)
                for block in step_blocks(text, "astral-sh/setup-uv"):
                    value = with_options(block).get("version", "")
                    if value:
                        add_usage(usage, "uv", value, repo)
                    value = with_options(block).get("python-version", "")
                    if value:
                        add_usage(usage, "uv python", value, repo)
                for block in step_blocks(text, "oven-sh/setup-bun"):
                    value = with_options(block).get("bun-version", "")
                    if value:
                        add_usage(usage, "bun", value, repo)
                for block in step_blocks(text, "taiki-e/install-action"):
                    for item in re.split(r"[,\s]+", with_options(block).get("tool", "")):
                        if item:
                            add_usage(usage, "cargo tool", item, repo)
                for ref in re.findall(r"taiki-e/install-action@([\w.-]+)", text):
                    if ref in ("nextest", "cargo-nextest"):
                        add_usage(usage, "cargo tool", "cargo-nextest", repo)
                env = dict(re.findall(r"^\s*([A-Z][A-Z0-9_]+):\s*([^\s#]+)\s*$", text, re.M))
                for name, version in re.findall(
                    r"cargo install ([A-Za-z0-9_-]+)(?: --version [\"']?([^\"'\s]+)[\"']?)?", text
                ):
                    version = env.get(version.lstrip("$"), version)
                    add_usage(usage, "cargo install", name + ("@" + version if version else ""), repo)
                for kind, pattern in RUN_PATTERNS:
                    for value in re.findall(pattern, text):
                        add_usage(usage, kind, value, repo)
            else:
                kind, pattern = PIN_FILES[relative]
                for value in re.findall(pattern, text):
                    add_usage(usage, kind, value, repo)
    return usage


def image_versions(parser):
    """The versions that the image has: {kind: set(values)}."""
    state = defaultdict(set)
    for kind, name, options in tool_entries(parser):
        if kind == VENDOR_KIND:
            continue
        versions = entry_versions(options, name)
        if kind == "toolcache":
            tool = options.get("dir", name)
            if tool == "node":
                state["node"] |= {series_of(version, "major") for version in versions}
            elif tool == "Python":
                state["python"] |= {series_of(version, "minor") for version in versions}
            elif tool == "uv":
                state["uv"] |= set(versions)
        elif kind == "cargo-tool":
            state["cargo tool"] |= {"%s@%s" % (name, version) for version in versions}
        elif kind == "bin" and name in BIN_PINS:
            image_key = {"docker-compose": "docker compose"}.get(name, name)
            state[image_key] |= set(versions)
    if parser.has_section("rust"):
        state["rust toolchain"] |= set(parser["rust"].get("toolchains", "").split())
        for key, value in parser["rust"].items():
            if key.startswith("toolchain-") and key.endswith("-targets"):
                toolchain = key[len("toolchain-"):-len("-targets")]
                state["rust target"] |= {"%s:%s" % (toolchain, target.split(":")[-1])
                                         for target in value.split()}
    if parser.has_section("uv"):
        state["uv python"].add(parser["uv"]["python"])
    if parser.has_section("playwright"):
        state["playwright"].add(parser["playwright"]["version"])
    return state


def has_pin(kind, have, value):
    """True when the image satisfies one pin of a repository."""
    if kind == "rust target":
        return any(item.endswith(":" + value) for item in have)
    if kind == "uv":
        return value in have or value == "latest"
    if kind == "uv python":
        return any(item == value or item.startswith(value + ".") for item in have)
    if kind == "cargo tool":
        tool, _, version = value.partition("@")
        return value in have or (not version and any(item.startswith(tool + "@") for item in have))
    return value in have


def compare_with_repos(parser, usage, repos):
    hosted = set(parser.get("repos", "github_hosted", fallback="").split()) if parser.has_section("repos") else set()
    lines = ["Repositories: " + ", ".join(repo for repo, _ in repos)]
    state = image_versions(parser)
    titles = {
        "rust toolchain": "Rust toolchains", "rust target": "Rust targets", "node": "Node.js",
        "python": "Python", "uv": "uv", "uv python": "Python for uv", "bun": "Bun",
        "playwright": "Playwright", "docker compose": "Docker Compose", "yq": "yq", "gh": "gh",
        "bats-core": "bats-core", "rclone": "rclone", "cargo tool": "Cargo tools (taiki-e/install-action)",
    }
    for kind, title in titles.items():
        pins = usage.get(kind, {})
        have = state.get(kind, set())
        if not pins:
            continue
        lines += ["", title + ". Image: " + (", ".join(sorted(have)) or "none")]
        for value, names in sorted(pins.items()):
            # A pin of a GitHub-hosted repository needs nothing from this image.
            local = sorted(names - hosted)
            elsewhere = sorted(names & hosted)
            if not local:
                lines.append("  -       %-34s GitHub-hosted: %s" % (value, ", ".join(elsewhere)))
                continue
            verdict = "ok" if has_pin(kind, have, value) else "MISSING"
            suffix = "  (GitHub-hosted: %s)" % ", ".join(elsewhere) if elsewhere else ""
            lines.append("  %-7s %-34s %s%s" % (verdict, value, ", ".join(local), suffix))
    if usage.get("cargo install"):
        lines += ["", "cargo install in the workflows. The image bakes none of these. The workflows cache the binary:"]
        lines += ["  -       %-34s %s" % (value, ", ".join(sorted(names)))
                  for value, names in sorted(usage["cargo install"].items())]
    return lines


def cmd_check(args):
    parser = load_requirements()
    sums = load_checksums()
    print("== Upstream ==")
    for name, options, versions in artifact_entries(parser):
        for version in versions:
            if not follows_upstream(options):
                print("%-24s %-20s exact pin" % (name, version))
                continue
            latest = newest_or_none(options, version)
            state = "current" if latest == version else "NEWER %s" % latest
            unlocked = [arch for arch in artifact_arches(options)
                        if sums.get(name, {}).get(version, {}).get(arch) is None]
            if unlocked:
                state += ". Not locked for " + ", ".join(unlocked)
            print("%-24s %-20s %s" % (name, version, state))
    print()
    print("== Repositories (patterns, not a YAML parser) ==")
    repos = read_repos(parser)
    if not repos:
        print("No repository found. See [repos] in requirements.ini.")
        return
    for line in compare_with_repos(parser, collect_usage(repos), repos):
        print(line)


# ---------------------------------------------------------------------------
# install. These functions run inside the image build.
# ---------------------------------------------------------------------------


def extract(archive, dest, strip=0):
    """Extract an archive to a directory.

    Return None. A file that is not an archive, or a gzipped file, is returned.
    """
    name = archive.name
    if name.endswith((".tar.gz", ".tgz", ".tar.xz")):
        flag = {"gz": "-z", "xz": "-J"}[name.rsplit(".", 1)[-1]]
        cmd = ["tar", "-x", flag, "-f", archive, "-C", dest, "--no-same-owner"]
        if strip:
            cmd.append("--strip-components=%d" % strip)
        run(cmd)
        return None
    if name.endswith(".zip"):
        run(["unzip", "-q", archive, "-d", dest])
        return None
    if name.endswith(".gz"):
        out = Path(dest) / name[:-3]
        with gzip.open(archive, "rb") as source, open(out, "wb") as target:
            shutil.copyfileobj(source, target)
        return out
    return Path(archive)


def install_file(source, dest, mode=0o755):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, dest)
    dest.chmod(mode)


def copy_into(source, dest):
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, dest, symlinks=True, dirs_exist_ok=True)


@contextlib.contextmanager
def unpacked(checksums, name, version, arch, options, strip=0):
    """Download, verify and extract one artifact. Yield its directory."""
    with fetch(checksums, name, version, arch) as archive:
        with tempfile.TemporaryDirectory(prefix="ci-runner-x-") as tmp:
            single = extract(archive, tmp, strip)
            yield Path(tmp), single


def tool_dir(options, version, arch):
    """The directory of one version of a tool in the runner tool cache.

    The last directory is the name of the architecture. An action that uses
    another name than the runner tool cache sets it with `arch_dir`.
    """
    arch_dir = render(options.get("arch_dir", "{tc_arch}"), arch, options)
    return Path(TOOL_CACHE) / options.get("dir", "") / version / arch_dir


def run_setup_python(source):
    """Run setup.sh of an extracted actions/python-versions archive.

    actions/setup-python runs the same script after a download. It copies the
    tree into the tool cache, adds the symlinks and installs the `pip` command.
    """
    env = dict(os.environ, AGENT_TOOLSDIRECTORY=TOOL_CACHE, RUNNER_TOOL_CACHE=TOOL_CACHE,
               PIP_NO_CACHE_DIR="1")
    run(["bash", "setup.sh"], cwd=str(source), env=env)


def install_toolcache(checksums, arch, name, options, versions):
    """Install versions into the runner tool cache, where the setup actions look."""
    for version in versions:
        dest = tool_dir(options, version, arch)
        with unpacked(checksums, name, version, arch, options, int(options.get("strip", "0"))) as (tmp, single):
            if options.get("layout") == "setup-python":
                run_setup_python(tmp)
            elif single is None:
                copy_into(tmp / render(options.get("subdir", "."), arch, options), dest)
            else:
                install_file(single, dest / name)
        Path(str(dest) + ".complete").touch()
        print("installed %s %s in %s" % (name, version, dest))


def install_cargo_tool(checksums, arch, name, options, versions):
    """Install a prebuilt binary into ~/.cargo/bin, where install-action puts tools."""
    use_runner_home()
    for version in versions:
        member = render(options.get("member", name), arch, options, version=version)
        with unpacked(checksums, name, version, arch, options) as (tmp, single):
            install_file(single or tmp / member, Path(RUNNER_HOME) / ".cargo" / "bin" / name)
        print("installed %s %s" % (name, version))


def install_bin(checksums, arch, name, options, versions):
    """Install a downloaded file or archive member to a path."""
    use_runner_home()
    for version in versions:
        dest = Path(render(options["dest"], arch, options, version=version, home=RUNNER_HOME))
        member = options.get("member")
        with unpacked(checksums, name, version, arch, options) as (tmp, single):
            if single is not None:
                install_file(single, dest)
            elif member:
                source = tmp / render(member, arch, options, version=version)
                if source.is_dir():
                    copy_into(source, dest)
                else:
                    install_file(source, dest)
            else:
                files = [path for path in tmp.iterdir() if path.is_file()]
                if len(files) != 1:
                    raise SystemExit("ci_runner: %s needs `member`. Its archive has %d files." % (name, len(files)))
                install_file(files[0], dest)
        for alias in options.get("symlink", "").split():
            link = dest.parent / alias
            if link.is_symlink() or link.exists():
                link.unlink()
            link.symlink_to(dest.name)
        print("installed %s %s in %s" % (name, version, dest))


def install_rust(checksums, arch, section):
    """Install rustup and each toolchain of [rust]."""
    use_runner_home()
    os.environ["CARGO_HOME"] = RUNNER_HOME + "/.cargo"
    os.environ["RUSTUP_HOME"] = RUNNER_HOME + "/.rustup"
    if not shutil.which("rustup"):
        with unpacked(checksums, "rustup", section["rustup"], arch, section) as (tmp, single):
            init = Path(tmp) / "rustup-init"
            shutil.copyfile(single, init)
            init.chmod(0o755)
            run([init, "-y", "--no-modify-path", "--profile", "minimal", "--default-toolchain", "none",
                 "--default-host", arch_tokens(arch)["gnu_triple"]])
    components = section.get("components", "").split()
    for toolchain in section.get("toolchains", "").split():
        cmd = ["rustup", "toolchain", "install", toolchain, "--profile", "minimal", "--no-self-update"]
        for component in section.get("toolchain-%s-components" % toolchain, " ".join(components)).split():
            cmd += ["--component", component]
        for target in section.get("toolchain-%s-targets" % toolchain, "").split():
            only, _, target_name = target.partition(":")
            if only in ARCHES:
                if only != arch:
                    continue
                target = target_name
            cmd += ["--target", target]
        run(cmd)
    if section.get("default"):
        run(["rustup", "default", section["default"]])
    for folder in ("tmp", "downloads", "update-hashes"):
        shutil.rmtree(Path(os.environ["RUSTUP_HOME"]) / folder, ignore_errors=True)
    print("installed rustup %s and %s" % (section["rustup"], " ".join(section.get("toolchains", "").split())))


def clean_apt():
    run(["apt-get", "clean"])
    shutil.rmtree("/var/lib/apt/lists", ignore_errors=True)


def install_apt(parser, arch):
    """Install the apt packages. Remove the vendor sources after the install."""
    require_user("root")
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    section = parser["apt"]
    run(["apt-get", "update"])
    with_recommends = section.get("with_recommends", "").split()
    packages = section.get("packages", "").split()
    # apt-get installs the recommends of a package in one step only, the step
    # that installs that package. This list goes first.
    if with_recommends:
        run(["apt-get", "install", "-y"] + with_recommends)
    if packages:
        run(["apt-get", "install", "-y", "--no-install-recommends"] + packages)
    for kind, name, vendor in tool_entries(parser):
        if kind != VENDOR_KIND or arch not in artifact_arches(vendor):
            continue
        key = Path("/etc/apt/trusted.gpg.d") / ("ci-runner-%s.asc" % name)
        source = Path("/etc/apt/sources.list.d") / ("ci-runner-%s.list" % name)
        key.write_text(http_get(vendor["key"]))
        source.write_text(render(vendor["source"], arch, codename=os_codename()) + "\n")
        run(["apt-get", "update"])
        cmd = ["apt-get", "install", "-y"]
        if vendor.get("recommends", "false").lower() != "true":
            cmd.append("--no-install-recommends")
        run(cmd + [vendor["package"]])
        # The packages stay. A job that runs `apt-get update` then reaches
        # Ubuntu only, so an outage of the vendor cannot fail that job.
        key.unlink()
        source.unlink()
        print("installed %s from %s" % (vendor["package"], vendor["source"].split()[1]))
    clean_apt()


def uv_binary(parser, arch):
    """The newest uv of the tool cache."""
    found = []
    for kind, name, options in tool_entries(parser):
        if kind == "toolcache" and options.get("dir", name) == "uv":
            for version in entry_versions(options, name):
                found.append((version, tool_dir(options, version, arch) / "uv"))
    if not found:
        raise SystemExit("ci_runner: requirements.ini has no uv entry")
    return max(found, key=lambda item: semver_key(item[0]))[1]


def node_bin(parser, arch):
    """The bin directory of the Node.js version that [playwright] names."""
    series = parser.get("playwright", "node", fallback="")
    for kind, name, options in tool_entries(parser):
        if kind == "toolcache" and options.get("dir", name) == "node":
            for version in entry_versions(options, name):
                if series_of(version, "major") == series:
                    return tool_dir(options, version, arch) / "bin"
    raise SystemExit("ci_runner: [playwright] node = %s is not in the node versions" % series)


def install_playwright_deps(parser, arch):
    """Install the OS libraries of the browsers. Same command as the workflow."""
    require_user("root")
    section = parser["playwright"]
    env = dict(os.environ, PATH=str(node_bin(parser, arch)) + ":" + os.environ.get("PATH", ""),
               DEBIAN_FRONTEND="noninteractive")
    run(["npx", "--yes", "playwright@" + section["version"], "install-deps"]
        + section.get("browsers", "").split(), env=env)
    clean_apt()
    shutil.rmtree("/root/.npm", ignore_errors=True)


def install_playwright(parser, arch):
    """Install the browsers of [playwright] for the runner user."""
    require_user(RUNNER)
    use_runner_home()
    section = parser["playwright"]
    env = dict(os.environ, PATH=str(node_bin(parser, arch)) + ":" + os.environ.get("PATH", ""))
    run(["npx", "--yes", "playwright@" + section["version"], "install"]
        + section.get("browsers", "").split(), env=env)
    marker = Path(RUNNER_HOME) / ".cache" / "ms-playwright" / ".ci_runner"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(section["version"] + "\n")
    shutil.rmtree(Path(RUNNER_HOME) / ".npm" / "_npx", ignore_errors=True)


def install_uv_python(parser, arch):
    """Install the interpreter that `uv python install` provisions for a workflow."""
    require_user(RUNNER)
    use_runner_home()
    uv = uv_binary(parser, arch)
    run([uv, "python", "install", parser["uv"]["python"]])
    run([uv, "python", "find", parser["uv"]["python"]])


def special_layers(parser, checksums, arch):
    """The installers of the sections that are not tool entries, by layer."""
    layers = {}
    if parser.has_section("apt"):
        layers[parser["apt"].get("layer", "apt")] = lambda: install_apt(parser, arch)
    if parser.has_section("rust"):
        layers[parser["rust"].get("layer", "rust")] = lambda: install_rust(checksums, arch, parser["rust"])
    if parser.has_section("uv"):
        layers[parser["uv"].get("layer", "uv-python")] = lambda: install_uv_python(parser, arch)
    if parser.has_section("playwright"):
        layers[parser["playwright"].get("deps-layer", "playwright-deps")] = lambda: install_playwright_deps(parser, arch)
        layers[parser["playwright"].get("layer", "playwright")] = lambda: install_playwright(parser, arch)
    return layers


def cmd_install(args):
    parser = load_requirements()
    checksums = load_checksums()
    arch = current_arch()
    layers = special_layers(parser, checksums, arch)
    for layer in args.layers:
        entries = [(kind, name, options) for kind, name, options in tool_entries(parser)
                   if kind != VENDOR_KIND and options.get("layer", name) == layer
                   and arch in artifact_arches(options)]
        if not entries and layer not in layers:
            raise SystemExit("ci_runner: requirements.ini has no entry for layer %s" % layer)
        for kind, name, options in entries:
            versions = entry_versions(options, name)
            if kind == "toolcache":
                install_toolcache(checksums, arch, name, options, versions)
            elif kind == "cargo-tool":
                install_cargo_tool(checksums, arch, name, options, versions)
            elif kind == "bin":
                install_bin(checksums, arch, name, options, versions)
        if layer in layers:
            layers[layer]()


# ---------------------------------------------------------------------------
# verify. This command runs inside the image, at the end of the build.
# ---------------------------------------------------------------------------


class Report:
    def __init__(self):
        self.failures = 0

    def check(self, label, ok, detail=""):
        print("%-5s %s%s" % ("PASS" if ok else "FAIL", label, (": " + detail) if detail and not ok else ""))
        if not ok:
            self.failures += 1


def version_check(report, cmd, expect, label):
    try:
        text = output(cmd).strip().replace("\n", " | ")
    except (OSError, subprocess.CalledProcessError) as error:
        report.check(label, False, str(error))
        return
    report.check(label, expect in text, "%s does not contain %s" % (text, expect))


def cmd_verify(args):
    parser = load_requirements()
    arch = current_arch()
    report = Report()
    use_runner_home()

    if parser.has_section("apt"):
        section = parser["apt"]
        packages = section.get("with_recommends", "").split() + section.get("packages", "").split()
        for kind, name, vendor in tool_entries(parser):
            if kind == VENDOR_KIND and arch in artifact_arches(vendor):
                packages.append(vendor["package"])
        installed = set()
        for line in output(["dpkg-query", "-W", "-f=${db:Status-Abbrev} ${Package}\n"]).splitlines():
            if line.startswith("ii "):
                installed.add(line.split()[1])
        missing = [package for package in packages if package not in installed]
        report.check("apt packages (%d)" % len(packages), not missing, ", ".join(missing))

    for kind, name, options in tool_entries(parser):
        if kind == VENDOR_KIND or arch not in artifact_arches(options):
            continue
        for version in entry_versions(options, name):
            values = {"version": version, "home": RUNNER_HOME}
            default_cmd = None
            if kind == "toolcache":
                values["dir"] = str(tool_dir(options, version, arch))
            elif kind == "cargo-tool":
                values["dest"] = RUNNER_HOME + "/.cargo/bin/" + name
                default_cmd = [values["dest"], "--version"]
            else:
                values["dest"] = render(options["dest"], arch, options, **values)
                default_cmd = [values["dest"], "--version"]
            command = options.get("version_cmd") or " ".join(default_cmd or [])
            if not command:
                continue
            expect = render(options.get("version_expect", "{version}"), arch, options, **values)
            version_check(report, render(command, arch, options, **values).split(), expect,
                          "%s %s" % (name, version))
            if options.get("layout") == "setup-python":
                # Workflows run `pip install` after actions/setup-python.
                version_check(report, [values["dir"] + "/bin/pip", "--version"], values["dir"] + "/",
                              "pip of %s %s" % (name, version))

    if parser.has_section("rust"):
        section = parser["rust"]
        report.check("rustup %s" % section["rustup"], (shutil.which("rustup") or "") != "")
        for toolchain in section.get("toolchains", "").split():
            expect = toolchain if is_release(toolchain) else "rustc"
            version_check(report, ["rustc", "+" + toolchain, "--version"], expect, "rust " + toolchain)
            targets = section.get("toolchain-%s-targets" % toolchain, "").split()
            if targets:
                installed = output(["rustup", "target", "list", "--toolchain", toolchain, "--installed"])
                for target in targets:
                    only, _, target_name = target.partition(":")
                    if only in ARCHES and only != arch:
                        continue
                    report.check("rust target %s (%s)" % (target_name if only in ARCHES else target, toolchain),
                                 (target_name if only in ARCHES else target) in installed)
        if section.get("default"):
            version_check(report, ["rustup", "show", "active-toolchain"], section["default"], "rust default")

    if parser.has_section("uv"):
        version_check(report, [uv_binary(parser, arch), "python", "find", parser["uv"]["python"]],
                      parser["uv"]["python"], "uv python")

    if parser.has_section("playwright"):
        marker = Path(RUNNER_HOME) / ".cache" / "ms-playwright" / ".ci_runner"
        have = marker.read_text().strip() if marker.is_file() else "none"
        report.check("playwright browsers", have == parser["playwright"]["version"],
                     "found %s" % have)

    print("%d checks failed" % report.failures if report.failures else "all checks passed")
    sys.exit(1 if report.failures else 0)


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def cmd_list(args):
    parser = load_requirements()
    print("%-18s %-36s %-16s %s" % ("requirement", "versions", "layer", "follows upstream"))
    for kind, name, options in tool_entries(parser):
        if kind == VENDOR_KIND:
            continue
        policy = options.get("update", "exact")
        if policy != "exact" and options.get("series"):
            policy += " (%s)" % options["series"]
        print("%-18s %-36s %-16s %s" % (name, " ".join(entry_versions(options, name)),
                                        options.get("layer", name), policy))
    if parser.has_section("rust"):
        section = parser["rust"]
        print("%-18s %-36s %-16s %s" % ("rustup", section.get("rustup", ""), section.get("layer", "rust"),
                                        section.get("rustup_update", "exact")))
        print("%-18s %-36s %-16s %s" % ("rust toolchains", " ".join(section.get("toolchains", "").split()),
                                        section.get("layer", "rust"), "repositories pin them"))
    if parser.has_section("uv"):
        print("%-18s %-36s %-16s %s" % ("uv python", parser["uv"]["python"],
                                        parser["uv"].get("layer", "uv-python"), "repositories pin it"))
    if parser.has_section("playwright"):
        print("%-18s %-36s %-16s %s" % ("playwright", parser["playwright"]["version"],
                                        parser["playwright"].get("layer", "playwright"), "repositories pin it"))
    if parser.has_section("apt"):
        section = parser["apt"]
        for key, title in (("with_recommends", "apt + recommends"), ("packages", "apt")):
            print("%-18s %-36s %-16s %s" % (title, "%d packages" % len(section.get(key, "").split()),
                                            section.get("layer", "apt"), "no"))


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    lock_parser = sub.add_parser("lock", help="resolve every artifact, write checksums.json")
    lock_parser.add_argument("--force", action="store_true", help="download also unchanged artifacts")
    lock_parser.set_defaults(func=lambda args: lock(force=args.force))
    bump_parser = sub.add_parser("bump", help="set a requirement to its newest version, then lock it")
    bump_parser.add_argument("names", nargs="*", help="NAME or NAME.SERIES, for example node.22")
    bump_parser.add_argument("--all", action="store_true", help="every requirement that follows upstream")
    bump_parser.add_argument("--to", help="set this version instead of the newest one")
    bump_parser.set_defaults(func=cmd_bump)
    sub.add_parser("check", help="show stale pins and drift from the repositories").set_defaults(func=cmd_check)
    install_parser = sub.add_parser("install", help="install layers (image build)")
    install_parser.add_argument("layers", nargs="+")
    install_parser.set_defaults(func=cmd_install)
    sub.add_parser("verify", help="check the installed tools (image build)").set_defaults(func=cmd_verify)
    sub.add_parser("list", help="show the requirements").set_defaults(func=cmd_list)
    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
