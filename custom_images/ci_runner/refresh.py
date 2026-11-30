#!/usr/bin/env python3
"""refresh.py - find and close the drift between the ci_runner image and the
repositories that the image serves.

The image pins the CI toolchains of the repositories in [repos] of
requirements.ini. Renovate updates those repositories. This script reads the
pins of the repositories, compares them with the image, and reports each
difference:

  ADD      the image does not have a value that a repository needs.
  BUMP     the image has a value that a repository replaced.
  UNKNOWN  a repository needs something this script cannot place.
  INFO     only a GitHub-hosted repository needs it. The image needs nothing.
  EXTRA    the image has a value that no repository needs (--prune removes it).
  CONFLICT two repositories pin different versions of one exact pin.

Commands:
  detect        Report the drift. Change nothing. Exit 1 when there is drift.
  apply         Write the drift to requirements.ini and lock checksums.json.
  lock          Resolve the artifacts and write checksums.json.
  build         Build the image for linux/amd64 and run verify.sh against it.
  publish       Commit requirements.ini and checksums.json and push master.
                That syncs custom_images/ to home-k8s-pub, which builds the
                image and pushes it to ghcr.io.
  tag           Wait for that public build, then move the four ARC scale sets
                to the new image tag.
  all           detect, apply, lock, build, publish, tag.

Examples:
  python3 refresh.py detect
  python3 refresh.py apply --prune
  python3 refresh.py all --prune
  python3 refresh.py all --no-build --no-tag

The reader of the workflows uses patterns, not a YAML parser, as
ci_runner.py check does. Read the report as a report. Review `apply` before
you build.

The paths of the repositories come from [repos] in requirements.ini, so they
stay in one place.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ci_runner as cr  # noqa: E402

REPO_ROOT = HERE.parent.parent
MANIFESTS = REPO_ROOT / "nauvoo-v2" / "manifests" / "infra" / "actions-runner"
PUB_REPO = "andrewthetechie/home-k8s-pub"
PUB_GIT = "https://github.com/%s.git" % PUB_REPO
PUB_ACTIONS = "https://github.com/%s/actions" % PUB_REPO
IMAGE_NAME = "ghcr.io/andrewthetechie/home-k8s-pub/ci_runner"
BUILD_WORKFLOW = "build_docker_images.yml"

K_RUST_TC = "rust toolchain"
K_RUST_COMP = "rust component"
K_RUST_TARGET = "rust target"
K_NODE = "node"
K_PYTHON = "python"
K_UV = "uv"
K_UV_PY = "uv python"
K_BUN = "bun"
K_PLAYWRIGHT = "playwright"
K_COMPOSE = "docker compose"
K_YQ = "yq"
K_GH = "gh"
K_BATS = "bats-core"
K_RCLONE = "rclone"
K_CARGO = "cargo tool"
K_CARGO_INSTALL = "cargo install"
K_APT = "apt"

# The files of a repository that pin a version of a tool.
PIN_FILES = {
    "rust-toolchain.toml": (K_RUST_TC, r'channel\s*=\s*"([^"]+)"'),
    ".python-version": (K_PYTHON, r"^\s*(\d+\.\d+)"),
    ".nvmrc": (K_NODE, r"^\s*v?(\d+)"),
    "package.json": (K_NODE, r'"node"\s*:\s*"[^\d]*(\d+)'),
    "pyproject.toml": (K_PYTHON, r'requires-python\s*=\s*"[>=~^]*\s*(\d+\.\d+)'),
    "package-lock.json": (
        K_PLAYWRIGHT,
        r'"node_modules/@playwright/test"\s*:\s*\{[^}]*?"version"\s*:\s*"([^"]+)"',
    ),
}

# A pin in the `run:` text of a workflow.
RUN_PATTERNS = (
    (K_COMPOSE, r"COMPOSE_VERSION=(v[\d.]+)"),
    (K_YQ, r"mikefarah/yq/releases/download/(v[\d.]+)/"),
    (K_GH, r"GH_CLI_VERSION=([\d.]+)"),
    (K_BATS, r"bats-core/archive/refs/tags/(v\d+\.\d+\.\d+)"),
    (K_RCLONE, r"rclone-(v[\d.]+)-linux"),
)
# A pin in the environment of a workflow.
ENV_PATTERNS = (
    (K_COMPOSE, r"\bCOMPOSE_VERSION\s*[:=]\s*[\"']?v?([\d.]+)"),
    (K_GH, r"\bGH_CLI_VERSION\s*[:=]\s*[\"']?([\d.]+)"),
    (K_RCLONE, r"\b(?:BACKUP_)?RCLONE_(?:VERSION|TAG)\s*[:=]\s*[\"']?v?([\d.]+)"),
    (K_BATS, r"\bBATS(?:_CORE)?_VERSION\s*[:=]\s*[\"']?v?([\d.]+)"),
    (K_YQ, r"\bYQ_VERSION\s*[:=]\s*[\"']?v?([\d.]+)"),
)
EXCLUDE_DIRS = {".git", "node_modules", "target", ".venv", "venv", "dist", "build", ".next"}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def read_text(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def line_of(text, offset):
    return text.count("\n", 0, offset) + 1


def split_list(value):
    """Split a comma- or space-separated list. Empty parts are dropped."""
    return [item for item in re.split(r"[,\s]+", value or "") if item]


def resolved_list(value):
    """split_list, but an unresolved `${{ ... }}` template gives no items."""
    if "${{" in (value or ""):
        return []
    return split_list(value)


def env_values(text):
    """The `NAME: value` entries of a file, including folded multi-line ones.

    It reads every level of the file, not only a job's `env:`. A value of a
    shell variable that no entry defines stays unresolved.
    """
    values = {}
    lines = text.split("\n")
    for index, line in enumerate(lines):
        match = re.match(r"^(\s*)([A-Za-z_][A-Za-z0-9_]*):\s*(.*)$", line)
        if not match:
            continue
        indent = len(match.group(1))
        name = match.group(2)
        rest = match.group(3).strip()
        if rest in (">-", ">", "|-", "|", ""):
            parts = []
            for follow in lines[index + 1:]:
                if not follow.strip():
                    parts.append("")
                    continue
                if len(follow) - len(follow.lstrip(" ")) <= indent:
                    break
                parts.append(follow.strip())
            joiner = " " if rest.startswith(">") else "\n"
            values[name] = joiner.join(part for part in parts if part)
        else:
            values[name] = rest.strip().strip("\"'")
    return values


def resolve(text, env):
    """Replace `${{ env.NAME }}` with the value of NAME. Other expressions stay."""
    def replace(match):
        expression = match.group(1).strip()
        found = re.match(r"env\.([A-Za-z_][A-Za-z0-9_]*)", expression)
        if found:
            return env.get(found.group(1), match.group(0))
        return match.group(0)

    return re.sub(r"\$\{\{\s*([^}]*?)\s*\}\}", replace, text)


def resolve_shell(text, env):
    """Replace `$NAME` and `${NAME}` with the value of NAME."""
    return re.sub(
        r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?",
        lambda match: env.get(match.group(1), match.group(0)),
        text,
    )


def matrix_values(text, name):
    """The values of one variable in the `include:` lists of a matrix."""
    return re.findall(r"^\s*-\s*%s:\s*[\"']?([^\"'\s]+)" % re.escape(name), text, re.M)


def expand_matrix(value, text, env):
    """One `${{ matrix.X }}` value becomes the values of the matrix."""
    value = value.strip().strip("\"'")
    found = re.fullmatch(r"\$\{\{\s*matrix\.([A-Za-z0-9_]+)\s*\}\}", value)
    if found:
        return matrix_values(text, found.group(1))
    return [value] if value else []


def relevant_target(target):
    """True for a target that a Linux runner of this image can install."""
    return "linux" in target or target.startswith("wasm32")


def arch_for_target(target):
    """The architecture of a target that names one, or an empty string."""
    if target.startswith("x86_64") or target.startswith("i686") or target.startswith("i586"):
        return "amd64"
    if target.startswith("aarch64"):
        return "arm64"
    return ""


def uses_blocks(text, action):
    """(block, offset, ref) of each step that uses one action.

    `action` is a remote action such as `actions/setup-node` or a local one
    such as `./.github/actions/setup-rust`. A step starts with `- uses:` or
    with `- name:` and `uses:` on the next line. The block holds the lines of
    the step after its `uses:` line.
    """
    pattern = re.compile(
        r"^(?P<indent>[ \t]*)(?P<dash>-)?\s*uses:\s*%s(?![-\w.])(?P<ref>@[^\n]*)?\n"
        % re.escape(action),
        re.M,
    )
    blocks = []
    for match in pattern.finditer(text):
        step_indent = len(match.group("indent")) - (0 if match.group("dash") else 2)
        lines = []
        for line in text[match.end():].split("\n"):
            if line.strip() and len(line) - len(line.lstrip(" ")) <= step_indent:
                break
            lines.append(line)
        ref = (match.group("ref") or "").lstrip("@").split("#")[0].strip()
        blocks.append(("\n".join(lines), match.start(), ref))
    return blocks


def step_options(block, env):
    """The options of the `with:` part of a step, with env values resolved."""
    options = {}
    lines = block.split("\n")
    in_with = False
    with_indent = 0
    for index, line in enumerate(lines):
        match = re.match(r"^(\s*)([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not match:
            continue
        indent = len(match.group(1))
        key = match.group(2)
        rest = match.group(3).strip()
        if key == "with":
            in_with = True
            with_indent = indent
            continue
        if not in_with or indent <= with_indent:
            continue
        if rest in (">-", ">", "|-", "|", ""):
            parts = []
            for follow in lines[index + 1:]:
                if not follow.strip():
                    parts.append("")
                    continue
                if len(follow) - len(follow.lstrip(" ")) <= indent:
                    break
                parts.append(follow.strip())
            options[key] = resolve(" ".join(part for part in parts if part), env)
        else:
            options[key] = resolve(rest.strip("\"'"), env)
    return options


def channel_from_ref(ref):
    """A toolchain name when a `uses:` ref names a channel, else None."""
    if ref in ("stable", "beta", "nightly"):
        return ref
    if re.fullmatch(r"\d+\.\d+\.\d+", ref):
        return ref
    if ref.startswith("nightly-"):
        return ref
    return None


# ---------------------------------------------------------------------------
# Reading the repositories
# ---------------------------------------------------------------------------


@dataclass
class Pin:
    kind: str
    value: str
    repo: str
    evidence: str
    toolchain: str = ""


@dataclass
class Row:
    verdict: str
    kind: str
    value: str
    repos: str = ""
    evidence: str = ""
    note: str = ""


@dataclass
class Edit:
    op: str
    section: str
    key: str
    value: str
    why: str
    detail: str = ""

    def describe(self):
        return "%-8s %-28s %-30s %s" % (self.op, self.section, self.key, self.why)


def repo_files(repo_path):
    """The pin files and the workflow files of a repository."""
    found = []
    for dirpath, dirnames, filenames in os.walk(repo_path):
        dirnames[:] = sorted(name for name in dirnames if name not in EXCLUDE_DIRS)
        for name in filenames:
            if name in PIN_FILES:
                found.append(Path(dirpath) / name)
    workflows = repo_path / ".github"
    if workflows.is_dir():
        for dirpath, dirnames, filenames in os.walk(workflows):
            dirnames[:] = sorted(name for name in dirnames if name not in EXCLUDE_DIRS)
            for name in filenames:
                if name.endswith((".yml", ".yaml")):
                    found.append(Path(dirpath) / name)
    return found


def composite_channel(repo_path):
    """The toolchain that a repository's setup-rust composite installs.

    It is `stable` for writers-app, and the channel of rust-toolchain.toml
    for the repositories that read that file. Empty when the action names no
    literal channel.
    """
    path = repo_path / ".github" / "actions" / "setup-rust" / "action.yml"
    if not path.is_file():
        return ""
    text = read_text(path)
    env = env_values(text)
    for block, _, ref in uses_blocks(text, "dtolnay/rust-toolchain"):
        channel = channel_from_ref(ref)
        if channel:
            return channel
        toolchain = step_options(block, env).get("toolchain", "")
        if toolchain and "${{" not in toolchain:
            return toolchain
    return ""


def scan_repo(repo, repo_path):
    """The pins of one repository, with the file and line of each."""
    pins = []
    files = repo_files(repo_path)
    channels = {}
    for path in files:
        if path.name != "rust-toolchain.toml":
            continue
        text = read_text(path)
        found = re.search(r'channel\s*=\s*"([^"]+)"', text)
        if found:
            channels[path.relative_to(repo_path).as_posix()] = (found.group(1), found.start())
    root = channels.get("rust-toolchain.toml")
    if not root and len(channels) == 1:
        root = list(channels.values())[0]
    root_channel = root[0] if root else ""
    fallback_channel = root_channel or composite_channel(repo_path)

    for path in files:
        rel = path.relative_to(repo_path).as_posix()
        text = read_text(path)
        if not text:
            continue

        def add(kind, value, offset, toolchain=""):
            value = (value or "").strip().strip("\"'")
            # A `${{ inputs.x }}` or `${{ steps.x.outputs.y }}` that no env
            # entry resolves is not a version. The caller of a composite
            # action supplies it, and that caller is scanned too.
            if not value or "${{" in value:
                return
            pins.append(
                Pin(kind, value, repo, "%s:%d" % (rel, line_of(text, offset)), toolchain)
            )

        if path.name == "rust-toolchain.toml":
            channel, channel_offset = channels.get(rel, ("", 0))
            for match in re.finditer(r'components\s*=\s*\[([^\]]*)\]', text):
                for component in re.findall(r'"([^"]+)"', match.group(1)):
                    add(K_RUST_COMP, component, match.start(), channel)
            for match in re.finditer(r'targets\s*=\s*\[([^\]]*)\]', text):
                for target in re.findall(r'"([^"]+)"', match.group(1)):
                    add(K_RUST_TARGET, target, match.start(), channel)
            add(K_RUST_TC, channel, channel_offset)
            continue
        if path.name in PIN_FILES:
            kind, pattern = PIN_FILES[path.name]
            for match in re.finditer(pattern, text, re.M):
                add(kind, match.group(1), match.start())
            continue
        if ".github" not in path.parts:
            continue

        env = env_values(text)

        for block, offset, ref in uses_blocks(text, "dtolnay/rust-toolchain"):
            options = step_options(block, env)
            toolchain = options.get("toolchain") or channel_from_ref(ref) or ""
            if toolchain:
                add(K_RUST_TC, toolchain, offset)
            for component in resolved_list(options.get("components", "")):
                add(K_RUST_COMP, component, offset, toolchain or fallback_channel)
            for target in resolved_list(options.get("targets", "")):
                add(K_RUST_TARGET, target, offset, toolchain or fallback_channel)

        for block, offset, ref in uses_blocks(text, "./.github/actions/setup-rust"):
            options = step_options(block, env)
            extra = options.get("extra-toolchain", "")
            if extra:
                add(K_RUST_TC, extra, offset)
            for component in resolved_list(options.get("extra-components", "")):
                add(K_RUST_COMP, component, offset, extra or fallback_channel)
            for component in resolved_list(options.get("components", "")):
                add(K_RUST_COMP, component, offset, fallback_channel)

        for match in re.finditer(r"rustup toolchain install(?:[ \t]+([^\n]+))?", text):
            raw = (match.group(1) or "").strip()
            if not raw:
                continue
            first = re.match(r"[\"']?([^\s\"']+)", raw)
            if not first:
                continue
            toolchain = resolve_shell(first.group(1), env)
            if "$" in toolchain or "{" in toolchain:
                continue
            add(K_RUST_TC, toolchain, match.start())
            rest = raw[first.end():]
            for component in re.findall(r"(?:-c|--component)\s+[\"']?([^\s\"']+)", rest):
                component = resolve_shell(component, env)
                if "$" not in component:
                    add(K_RUST_COMP, component, match.start(), toolchain)

        for match in re.finditer(r"rustup target add[ \t]+([^\n]+)", text):
            raw = match.group(1).split("&&")[0].split("|")[0].strip()
            found = re.fullmatch(r"\$\{\{\s*matrix\.([A-Za-z0-9_]+)\s*\}\}", raw)
            if found:
                targets = [v for v in matrix_values(text, found.group(1)) if relevant_target(v)]
            else:
                target = resolve_shell(raw.strip("\"'"), env)
                targets = [target] if relevant_target(target) and "$" not in target else []
            for target in targets:
                add(K_RUST_TARGET, target, match.start(), fallback_channel)

        for match in re.finditer(r"COVERAGE_TOOLCHAIN\s*:\s*[\"']?([A-Za-z0-9._-]+)", text):
            add(K_RUST_TC, match.group(1), match.start())

        for block, offset, ref in uses_blocks(text, "actions/setup-node"):
            options = step_options(block, env)
            for value in expand_matrix(options.get("node-version", ""), text, env):
                if re.fullmatch(r"\d+", value):
                    add(K_NODE, value, offset)

        for block, offset, ref in uses_blocks(text, "actions/setup-python"):
            options = step_options(block, env)
            for value in expand_matrix(options.get("python-version", ""), text, env):
                if re.fullmatch(r"\d+\.\d+", value):
                    add(K_PYTHON, value, offset)

        for block, offset, ref in uses_blocks(text, "astral-sh/setup-uv"):
            options = step_options(block, env)
            for value in expand_matrix(options.get("version", ""), text, env):
                if value == "latest" or re.fullmatch(r"\d+\.\d+\.\d+", value):
                    add(K_UV, value, offset)
            value = options.get("python-version", "")
            if re.fullmatch(r"\d+\.\d+", value):
                add(K_UV_PY, value, offset)

        for block, offset, ref in uses_blocks(text, "oven-sh/setup-bun"):
            options = step_options(block, env)
            value = options.get("bun-version", "")
            if re.fullmatch(r"\d+\.\d+\.\d+", value):
                add(K_BUN, value, offset)

        for block, offset, ref in uses_blocks(text, "taiki-e/install-action"):
            options = step_options(block, env)
            for item in resolved_list(options.get("tool", "")):
                if "@" in item:
                    tool, _, version = item.partition("@")
                    if re.fullmatch(r"\d+\.\d+\.\d+", version):
                        add(K_CARGO, item, offset)
                    else:
                        add(K_CARGO, tool, offset)
                else:
                    add(K_CARGO, item, offset)
            if ref in ("nextest", "cargo-nextest"):
                add(K_CARGO, "cargo-nextest", offset)

        for match in re.finditer(
            r"cargo install ([A-Za-z0-9_-]+)(?: --version [\"']?([^\"'\s]+)[\"']?)?", text
        ):
            name = match.group(1)
            version = match.group(2)
            if version:
                version = resolve_shell(version, env) if version.startswith("$") else version
                add(K_CARGO_INSTALL, "%s@%s" % (name, version), match.start())
            else:
                add(K_CARGO_INSTALL, name, match.start())

        for match in re.finditer(r"apt-get install([^\n]*)", text):
            for token in match.group(1).split():
                token = token.strip("\"'")
                if not token or token.startswith("-"):
                    continue
                if any(char in token for char in "$\\&|;=:"):
                    continue
                if re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", token):
                    add(K_APT, token, match.start())

        for block, offset, ref in uses_blocks(text, "./.github/actions/setup-apt"):
            options = step_options(block, env)
            for package in resolved_list(options.get("packages", "")):
                if re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", package):
                    add(K_APT, package, offset)

        for kind, pattern in ENV_PATTERNS:
            for match in re.finditer(pattern, text):
                add(kind, match.group(1), match.start())

        for kind, pattern in RUN_PATTERNS:
            for match in re.finditer(pattern, text):
                add(kind, match.group(1).lstrip("v"), match.start())

        if "runs:" in text:
            value = cr.input_default(text, "node-version")
            if value and re.fullmatch(r"\d+", value):
                add(K_NODE, value, 0)

    return pins


def collect_pins(parser):
    repos = cr.read_repos(parser)
    pins = []
    for repo, path in repos:
        pins.extend(scan_repo(repo, path))
    seen = set()
    unique = []
    for pin in pins:
        key = (pin.kind, pin.value, pin.repo, pin.toolchain)
        if key in seen:
            continue
        seen.add(key)
        unique.append(pin)
    return repos, unique


# ---------------------------------------------------------------------------
# The image
# ---------------------------------------------------------------------------


def image_state(parser):
    """The values that requirements.ini installs, with their section names."""
    state = {
        "rust_toolchains": [],
        "rust_global_components": [],
        "rust_components": {},
        "rust_targets": {},
        "node": [],
        "python": [],
        "uv": [],
        "uv_python": "",
        "bins": {},
        "cargo": {},
        "playwright": "",
        "playwright_node": "",
        "apt": set(),
        "apt_vendor": [],
        "node_section": "",
        "python_section": "",
        "uv_sections": [],
        "uv_latest": "",
        "options": {},
    }
    for kind, name, options in cr.tool_entries(parser):
        state["options"][(kind, name)] = options
        if kind == "apt-vendor":
            state["apt_vendor"].append((name, options.get("package", "")))
            continue
        versions = cr.entry_versions(options, name)
        if kind == "toolcache":
            tool = options.get("dir", name)
            if tool == "node":
                state["node_section"] = state["node_section"] or name
                for version in versions:
                    state["node"].append((name, version, cr.series_of(version, "major")))
            elif tool == "Python":
                state["python_section"] = state["python_section"] or name
                for version in versions:
                    state["python"].append((name, version, cr.series_of(version, "minor")))
            elif tool == "uv":
                state["uv_sections"].append(name)
                for version in versions:
                    state["uv"].append((name, version))
                if options.get("update") == "uv-ndjson":
                    state["uv_latest"] = name
        elif kind == "cargo-tool":
            state["cargo"][name] = (name, versions[0])
        elif kind == "bin":
            state["bins"][name] = (name, versions[0])
    if parser.has_section("rust"):
        section = parser["rust"]
        state["rust_toolchains"] = section.get("toolchains", "").split()
        state["rust_global_components"] = section.get("components", "").split()
        for key, value in section.items():
            if key.startswith("toolchain-") and key.endswith("-components"):
                toolchain = key[len("toolchain-"):-len("-components")]
                state["rust_components"][toolchain] = value.split()
            elif key.startswith("toolchain-") and key.endswith("-targets"):
                toolchain = key[len("toolchain-"):-len("-targets")]
                targets = []
                for item in value.split():
                    arch, _, target = item.partition(":")
                    if not target:
                        arch, target = "", item
                    targets.append((arch, target))
                state["rust_targets"][toolchain] = targets
    if parser.has_section("apt"):
        state["apt"] |= set(parser["apt"].get("packages", "").split())
        state["apt"] |= set(parser["apt"].get("with_recommends", "").split())
    if parser.has_section("uv"):
        state["uv_python"] = parser["uv"].get("python", "")
    if parser.has_section("playwright"):
        state["playwright"] = parser["playwright"].get("version", "")
        state["playwright_node"] = parser["playwright"].get("node", "")
    return state


# ---------------------------------------------------------------------------
# Upstream versions
# ---------------------------------------------------------------------------

_UPSTREAM = {}


def upstream(spec):
    if spec not in _UPSTREAM:
        try:
            _UPSTREAM[spec] = cr.upstream_versions(spec)
        except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError) as error:
            print("note: cannot read %s: %s" % (spec, error))
            _UPSTREAM[spec] = []
    return _UPSTREAM[spec]


def newest_in(spec, want, level):
    """The newest release of one series, for example the newest node 27.x."""
    candidates = [
        version for version in upstream(spec)
        if cr.is_release(version) and cr.series_of(version, level) == want
    ]
    return max(candidates, key=cr.semver_key) if candidates else None


def newest_upstream(options, current):
    try:
        return cr.newest(options, current)
    except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError) as error:
        print("note: cannot read %s: %s" % (options.get("update"), error))
        return None


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------


def repos_of(pins):
    return ", ".join(sorted({pin.repo for pin in pins}))


def evidence_of(pins):
    seen = []
    for pin in pins:
        if pin.evidence not in seen:
            seen.append(pin.evidence)
    return " ".join(seen[:2])


def only_hosted(pins, hosted):
    return all(pin.repo in hosted for pin in pins)


def local_pins(pins, hosted):
    return [pin for pin in pins if pin.repo not in hosted]


def base_image():
    text = read_text(HERE / "Dockerfile")
    image = re.search(r"^ARG BASE_IMAGE=(\S+)", text, re.M)
    tag = re.search(r"^ARG BASE_TAG=(\S+)", text, re.M)
    if not image or not tag:
        return None
    return "%s:%s" % (image.group(1), tag.group(1))


def base_packages():
    """The packages of the base image, or None when it is not on this machine."""
    image = base_image()
    if not image:
        return None
    try:
        present = subprocess.run(
            ["docker", "image", "inspect", image],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
        )
        if present.returncode != 0:
            return None
        result = subprocess.run(
            ["docker", "run", "--rm", "--platform", "linux/amd64", "--entrypoint", "dpkg-query",
             image, "-W", "-f=${Package}\\n"],
            capture_output=True, text=True, timeout=180,
        )
        if result.returncode != 0:
            return None
        return set(result.stdout.split())
    except (OSError, subprocess.SubprocessError):
        return None


def pick_exact(pins, current, hosted):
    """(value, note) for an exact pin. Keep the current value when a repository
    still pins it, so a conflicting pin does not rebuild the image."""
    values = Counter(pin.value for pin in pins)
    if current and current in values:
        others = sorted(value for value in values if value != current)
        note = ("also pinned: " + ", ".join(others)) if others else ""
        return current, note
    if not local_pins(pins, hosted):
        return current, "GitHub-hosted"
    best = sorted(values, key=lambda value: (values[value], cr.semver_key(value)), reverse=True)[0]
    note = ""
    if len(values) > 1:
        note = "CONFLICT: " + ", ".join(sorted(values))
    return best, note


def build_plan(parser, pins, hosted, prune=False, base=None):
    """The rows to report and the edits that close the drift."""
    state = image_state(parser)
    by = defaultdict(list)
    for pin in pins:
        by[pin.kind].append(pin)
    rows = []
    edits = []
    referenced = defaultdict(set)
    for pin in pins:
        referenced[pin.kind].add(pin.value)

    # Rust toolchains, components and targets.
    toolchain_values = defaultdict(list)
    for pin in by.get(K_RUST_TC, []):
        toolchain_values[pin.value].append(pin)
    for value in sorted(toolchain_values):
        group = toolchain_values[value]
        if value in state["rust_toolchains"]:
            rows.append(Row("OK", K_RUST_TC, value, repos_of(group), evidence_of(group)))
        elif only_hosted(group, hosted):
            rows.append(Row("INFO", K_RUST_TC, value, repos_of(group), evidence_of(group), "GitHub-hosted"))
        else:
            rows.append(Row("ADD", K_RUST_TC, value, repos_of(group), evidence_of(group)))
            edits.append(Edit("append", "rust", "toolchains", value,
                              "toolchain of " + repos_of(group)))
            edits.append(Edit("comment", "rust", "", value, "",
                              "%s (rust-toolchain.toml)." % repos_of(group)))

    component_values = defaultdict(list)
    for pin in by.get(K_RUST_COMP, []):
        component_values[(pin.toolchain, pin.value)].append(pin)
    for (toolchain, component), group in sorted(component_values.items()):
        if not toolchain:
            rows.append(Row("UNKNOWN", K_RUST_COMP, component, repos_of(group), evidence_of(group),
                            "no toolchain"))
            continue
        effective = state["rust_components"].get(toolchain, state["rust_global_components"])
        label = "%s:%s" % (toolchain, component)
        if component in effective:
            rows.append(Row("OK", K_RUST_COMP, label, repos_of(group), evidence_of(group)))
            continue
        if only_hosted(group, hosted) and toolchain not in state["rust_toolchains"]:
            rows.append(Row("INFO", K_RUST_COMP, label, repos_of(group), evidence_of(group), "GitHub-hosted"))
            continue
        rows.append(Row("ADD", K_RUST_COMP, label, repos_of(group), evidence_of(group)))
        existing = list(state["rust_components"].get(toolchain, state["rust_global_components"]))
        if component not in existing:
            existing.append(component)
        edits.append(Edit("set", "rust", "toolchain-%s-components" % toolchain, " ".join(existing),
                          "component of " + repos_of(group)))

    target_values = defaultdict(list)
    for pin in by.get(K_RUST_TARGET, []):
        target_values[(pin.toolchain, pin.value)].append(pin)
    for (toolchain, target), group in sorted(target_values.items()):
        if not toolchain:
            rows.append(Row("UNKNOWN", K_RUST_TARGET, target, repos_of(group), evidence_of(group),
                            "no toolchain"))
            continue
        arch = arch_for_target(target)
        present = any(
            name == target and arch_name in ("", arch)
            for arch_name, name in state["rust_targets"].get(toolchain, [])
        )
        label = "%s:%s" % (toolchain, target)
        if present:
            rows.append(Row("OK", K_RUST_TARGET, label, repos_of(group), evidence_of(group)))
            continue
        if only_hosted(group, hosted) and toolchain not in state["rust_toolchains"]:
            rows.append(Row("INFO", K_RUST_TARGET, label, repos_of(group), evidence_of(group), "GitHub-hosted"))
            continue
        rows.append(Row("ADD", K_RUST_TARGET, label, repos_of(group), evidence_of(group)))
        existing = ["%s:%s" % (a, t) if a else t for a, t in state["rust_targets"].get(toolchain, [])]
        item = "%s:%s" % (arch, target) if arch else target
        if item not in existing:
            existing.append(item)
        edits.append(Edit("set", "rust", "toolchain-%s-targets" % toolchain, " ".join(existing),
                          "target of " + repos_of(group)))

    # Node.js.
    majors = {major for _, _, major in state["node"]}
    node_values = defaultdict(list)
    for pin in by.get(K_NODE, []):
        node_values[pin.value].append(pin)
    for value in sorted(node_values):
        group = node_values[value]
        if value in majors:
            rows.append(Row("OK", K_NODE, value, repos_of(group), evidence_of(group)))
        elif only_hosted(group, hosted):
            rows.append(Row("INFO", K_NODE, value, repos_of(group), evidence_of(group), "GitHub-hosted"))
        else:
            newest = newest_in("node-index", value, "major")
            if not newest:
                rows.append(Row("UNKNOWN", K_NODE, value, repos_of(group), evidence_of(group),
                                "nodejs.org has no release of this major"))
            else:
                rows.append(Row("ADD", K_NODE, "%s (%s)" % (value, newest), repos_of(group),
                                evidence_of(group)))
                edits.append(Edit("append", "toolcache:" + state["node_section"], "versions", newest,
                                  "node %s of %s" % (value, repos_of(group))))

    # Python.
    minors = {minor for _, _, minor in state["python"]}
    python_values = defaultdict(list)
    for pin in by.get(K_PYTHON, []):
        python_values[pin.value].append(pin)
    for value in sorted(python_values):
        group = python_values[value]
        if value in minors:
            rows.append(Row("OK", K_PYTHON, value, repos_of(group), evidence_of(group)))
        elif only_hosted(group, hosted):
            rows.append(Row("INFO", K_PYTHON, value, repos_of(group), evidence_of(group), "GitHub-hosted"))
        else:
            newest = newest_in("python-manifest", value, "minor")
            if not newest:
                rows.append(Row("UNKNOWN", K_PYTHON, value, repos_of(group), evidence_of(group),
                                "actions/python-versions has no release of this minor"))
            else:
                rows.append(Row("ADD", K_PYTHON, "%s (%s)" % (value, newest), repos_of(group),
                                evidence_of(group)))
                edits.append(Edit("append", "toolcache:" + state["python_section"], "versions", newest,
                                  "python %s of %s" % (value, repos_of(group))))

    # uv. A pinned uv version needs an entry of its own. The "latest" request
    # keeps the uv-latest entry.
    existing_uv = {version for _, version in state["uv"]}
    pinned_uv = sorted({pin.value for pin in by.get(K_UV, [])
                        if pin.value != "latest" and pin.repo not in hosted})
    for value in sorted({pin.value for pin in by.get(K_UV, [])}):
        group = [pin for pin in by[K_UV] if pin.value == value]
        if value == "latest":
            if state["uv_latest"]:
                rows.append(Row("OK", K_UV, value, repos_of(group), evidence_of(group)))
            else:
                rows.append(Row("UNKNOWN", K_UV, value, repos_of(group), evidence_of(group),
                                "no uv entry follows upstream"))
            continue
        if value in existing_uv:
            rows.append(Row("OK", K_UV, value, repos_of(group), evidence_of(group)))
        elif only_hosted(group, hosted):
            rows.append(Row("INFO", K_UV, value, repos_of(group), evidence_of(group), "GitHub-hosted"))
        else:
            rows.append(Row("ADD", K_UV, value, repos_of(group), evidence_of(group)))
    if pinned_uv and not set(pinned_uv) <= existing_uv:
        section = "uv-pinned" if "uv-pinned" in state["uv_sections"] else ""
        if section:
            edits.append(Edit("set", "toolcache:" + section, "versions", " ".join(pinned_uv),
                              "pinned uv of " + repos_of([p for p in by[K_UV] if p.value in pinned_uv])))
        else:
            edits.append(Edit(
                "add_section", "toolcache:uv-pinned", "",
                "\n".join([
                    "layer = uv",
                    "dir = uv",
                    "arch_dir = {uname_arch}",
                    "versions = " + " ".join(pinned_uv),
                    "url = https://github.com/astral-sh/uv/releases/download/{version}/uv-{uname_arch}-unknown-linux-musl.tar.gz",
                    "checksum = https://raw.githubusercontent.com/astral-sh/versions/main/v1/uv.ndjson",
                    "checksum_format = ndjson",
                    "subdir = uv-{uname_arch}-unknown-linux-musl",
                    "version_cmd = {dir}/uv --version",
                ]),
                "pinned uv of " + repos_of([p for p in by[K_UV] if p.value in pinned_uv]),
            ))
    if state["uv_latest"]:
        options = state["options"][("toolcache", state["uv_latest"])]
        current = [v for name, v in state["uv"] if name == state["uv_latest"]]
        if current:
            newer = newest_upstream(options, current[0])
            if newer and newer != current[0]:
                rows.append(Row("BUMP", K_UV, "%s -> %s" % (current[0], newer), "latest request",
                                "uv-ndjson"))
                edits.append(Edit("set", "toolcache:" + state["uv_latest"], "version", newer,
                                  "newest uv for a latest request"))

    # Python for uv.
    uv_python_values = defaultdict(list)
    for pin in by.get(K_UV_PY, []):
        uv_python_values[pin.value].append(pin)
    for value in sorted(uv_python_values):
        group = uv_python_values[value]
        if cr.series_of(state["uv_python"], "minor") == value:
            rows.append(Row("OK", K_UV_PY, value, repos_of(group), evidence_of(group)))
        elif only_hosted(group, hosted):
            rows.append(Row("INFO", K_UV_PY, value, repos_of(group), evidence_of(group), "GitHub-hosted"))
        else:
            newest = newest_in("python-manifest", value, "minor")
            if not newest:
                rows.append(Row("UNKNOWN", K_UV_PY, value, repos_of(group), evidence_of(group),
                                "actions/python-versions has no release of this minor"))
            else:
                rows.append(Row("ADD", K_UV_PY, "%s (%s)" % (value, newest), repos_of(group),
                                evidence_of(group)))
                edits.append(Edit("set", "uv", "python", newest,
                                  "uv interpreter of " + repos_of(group)))

    # Bun, Playwright and the exact binaries of the workflows.
    for kind, section in ((K_BUN, "bin:bun"), (K_COMPOSE, "bin:docker-compose"),
                          (K_GH, "bin:gh"), (K_BATS, "bin:bats-core"),
                          (K_RCLONE, "bin:rclone"), (K_YQ, "bin:yq")):
        group = by.get(kind, [])
        if not group:
            continue
        name = section.split(":", 1)[1]
        current = state["bins"].get(name, (name, ""))[1]
        value, note = pick_exact(group, current, hosted)
        if note == "GitHub-hosted":
            rows.append(Row("INFO", kind, current or "none", repos_of(group), evidence_of(group), note))
            continue
        if current and value == current:
            rows.append(Row("OK", kind, current, repos_of(group), evidence_of(group), note))
            continue
        if not current:
            rows.append(Row("UNKNOWN", kind, value, repos_of(group), evidence_of(group),
                            "no [%s] section" % section))
            continue
        rows.append(Row("BUMP", kind, "%s -> %s" % (current, value), repos_of(group),
                        evidence_of(group), note))
        edits.append(Edit("set", section, "version", value, "pin of " + repos_of(group)))

    # Playwright.
    playwright_values = defaultdict(list)
    for pin in by.get(K_PLAYWRIGHT, []):
        playwright_values[pin.value].append(pin)
    if playwright_values:
        values = Counter({value: len(group) for value, group in playwright_values.items()})
        current = state["playwright"]
        newest = max(values, key=lambda value: (values[value], cr.semver_key(value)))
        group = playwright_values[newest]
        if current == newest:
            rows.append(Row("OK", K_PLAYWRIGHT, current, repos_of(group), evidence_of(group)))
        elif only_hosted(group, hosted) and current:
            rows.append(Row("INFO", K_PLAYWRIGHT, newest, repos_of(group), evidence_of(group), "GitHub-hosted"))
        else:
            rows.append(Row("BUMP", K_PLAYWRIGHT, "%s -> %s" % (current or "none", newest),
                            repos_of(group), evidence_of(group)))
            edits.append(Edit("set", "playwright", "version", newest, "lockfile of " + repos_of(group)))
            if state["playwright_node"] not in {major for _, _, major in state["node"]}:
                edits.append(Edit("set", "playwright", "node",
                                  sorted({major for _, _, major in state["node"]})[-1],
                                  "the node version that runs npx"))

    # Cargo tools.
    cargo_by_tool = defaultdict(list)
    for pin in by.get(K_CARGO, []):
        tool, _, version = pin.value.partition("@")
        cargo_by_tool[tool].append((pin, version))
    for tool in sorted(cargo_by_tool):
        group = cargo_by_tool[tool]
        pins_only = [item[0] for item in group]
        versions = Counter(item[1] for item in group if item[1])
        if tool not in state["cargo"]:
            if only_hosted(pins_only, hosted):
                rows.append(Row("INFO", K_CARGO, tool, repos_of(pins_only), evidence_of(pins_only), "GitHub-hosted"))
            else:
                rows.append(Row("UNKNOWN", K_CARGO, tool, repos_of(pins_only), evidence_of(pins_only),
                                "add a [cargo-tool:%s] section" % tool))
            continue
        current = state["cargo"][tool][1]
        if not versions or current in versions:
            note = ""
            others = sorted(value for value in versions if value != current)
            if others:
                note = "also pinned: " + ", ".join(others)
            rows.append(Row("OK", K_CARGO, "%s@%s" % (tool, current), repos_of(pins_only),
                            evidence_of(pins_only), note))
            continue
        if only_hosted(pins_only, hosted):
            rows.append(Row("INFO", K_CARGO, "%s@%s" % (tool, current), repos_of(pins_only),
                            evidence_of(pins_only), "GitHub-hosted"))
            continue
        best = sorted(versions, key=lambda value: (versions[value], cr.semver_key(value)), reverse=True)[0]
        note = "CONFLICT: " + ", ".join(sorted(versions)) if len(versions) > 1 else ""
        rows.append(Row("BUMP", K_CARGO, "%s@%s -> %s" % (tool, current, best), repos_of(pins_only),
                        evidence_of(pins_only), note))
        edits.append(Edit("set", "cargo-tool:" + tool, "version", best, "pin of " + repos_of(pins_only)))

    # apt packages.
    apt_group = by.get(K_APT, [])
    if apt_group:
        vendor_packages = {package for _, package in state["apt_vendor"]}
        if base is None:
            rows.append(Row("INFO", K_APT, "%d packages" % len({p.value for p in apt_group}), "",
                            "", "base image not on this machine; apt not compared"))
        else:
            for value in sorted({pin.value for pin in apt_group}):
                group = [pin for pin in apt_group if pin.value == value]
                if value in state["apt"] or value in vendor_packages or value in base:
                    rows.append(Row("OK", K_APT, value, repos_of(group), evidence_of(group)))
                    continue
                vendor = next((section for section, package in state["apt_vendor"]
                               if package.rsplit("-", 1)[0] == value.rsplit("-", 1)[0]), "")
                if vendor:
                    rows.append(Row("BUMP", K_APT, "%s (vendor %s)" % (value, vendor),
                                    repos_of(group), evidence_of(group)))
                    edits.append(Edit("set", "apt-vendor:" + vendor, "package", value,
                                      "package of " + repos_of(group)))
                elif only_hosted(group, hosted):
                    rows.append(Row("INFO", K_APT, value, repos_of(group), evidence_of(group), "GitHub-hosted"))
                else:
                    rows.append(Row("ADD", K_APT, value, repos_of(group), evidence_of(group)))
                    edits.append(Edit("append", "apt", "packages", value, "package of " + repos_of(group)))

    # Values that no repository needs.
    extras = []
    for toolchain in state["rust_toolchains"]:
        if toolchain not in referenced[K_RUST_TC]:
            extras.append((K_RUST_TC, toolchain, "rust", "toolchains"))
    for section, version, major in state["node"]:
        if major not in referenced[K_NODE] and major != state["playwright_node"]:
            extras.append((K_NODE, version, "toolcache:" + section, "versions"))
    for section, version, minor in state["python"]:
        if minor not in referenced[K_PYTHON] and minor != cr.series_of(state["uv_python"], "minor"):
            extras.append((K_PYTHON, version, "toolcache:" + section, "versions"))
    for section, version in state["uv"]:
        if section != state["uv_latest"] and version not in referenced[K_UV]:
            extras.append((K_UV, version, "toolcache:" + section, "versions"))
    for kind, section in ((K_BUN, "bun"), (K_COMPOSE, "docker-compose"), (K_GH, "gh"),
                          (K_BATS, "bats-core"), (K_RCLONE, "rclone"), (K_YQ, "yq")):
        if section in state["bins"] and not referenced[kind]:
            extras.append((kind, state["bins"][section][1], "bin:" + section, "version"))
    for tool in state["cargo"]:
        if tool not in {pin.value.partition("@")[0] for pin in by.get(K_CARGO, [])}:
            extras.append((K_CARGO, state["cargo"][tool][1], "cargo-tool:" + tool, "version"))
    if base is not None:
        needed = {pin.value for pin in apt_group}
        for package in sorted(state["apt"]):
            if package not in needed:
                extras.append((K_APT, package, "apt", "packages"))
    for kind, value, section, key in extras:
        note = "%s.%s" % (section, key)
        if kind == K_APT:
            # An apt package that no workflow installs can still be a
            # dependency of another package, for example zstd for a nextest
            # archive. Keep it, and report it.
            note += " (kept: apt is not pruned)"
        rows.append(Row("EXTRA", kind, value, "", "", note))
        if prune and kind != K_APT:
            edits.append(Edit("remove", section, key, value, "no repository needs it"))
            if kind == K_RUST_TC:
                edits.append(Edit("remove_key", "rust", "toolchain-%s-components" % value, "", ""))
                edits.append(Edit("remove_key", "rust", "toolchain-%s-targets" % value, "", ""))

    return rows, edits


# ---------------------------------------------------------------------------
# requirements.ini, with the comments kept
# ---------------------------------------------------------------------------


class Ini:
    def __init__(self, path):
        self.path = Path(path)
        self.lines = self.path.read_text(encoding="utf-8").split("\n")
        self.dirty = False

    def bounds(self, title):
        start = None
        for index, line in enumerate(self.lines):
            stripped = line.strip()
            if not (stripped.startswith("[") and stripped.endswith("]")):
                continue
            if start is None:
                if stripped[1:-1] == title:
                    start = index
            else:
                return start, index
        if start is None:
            raise KeyError(title)
        return start, len(self.lines)

    def key_line(self, start, end, key):
        pattern = re.compile(r"^\s*%s\s*=" % re.escape(key))
        for index in range(start + 1, end):
            if pattern.match(self.lines[index]):
                return index
        return None

    def continuation(self, index, end):
        last = index
        for follow in range(index + 1, end):
            line = self.lines[follow]
            if not line.strip() or not line.startswith((" ", "\t")):
                break
            last = follow
        return last

    def get_value(self, title, key):
        start, end = self.bounds(title)
        index = self.key_line(start, end, key)
        if index is None:
            return None
        match = re.match(r"^\s*%s\s*=(.*)$" % re.escape(key), self.lines[index])
        rest = match.group(1).strip()
        if rest:
            return rest
        last = self.continuation(index, end)
        return " ".join(self.lines[follow].strip() for follow in range(index + 1, last + 1))

    def set_value(self, title, key, value):
        start, end = self.bounds(title)
        index = self.key_line(start, end, key)
        if index is None:
            self.add_key(title, key, value)
            return
        match = re.match(r"^\s*%s\s*=(.*)$" % re.escape(key), self.lines[index])
        old = match.group(1).strip()
        last = self.continuation(index, end)
        if last > index:
            del self.lines[index + 1:last + 1]
        self.lines[index] = "%s = %s" % (key, value)
        self.dirty = True
        # A comment in the section that names the old version would be stale.
        # Replace only a whole version, so "1.4.2" does not touch "11.4.2".
        if old and old != value and " " not in old:
            start, end = self.bounds(title)
            pattern = re.compile(r"(?<![\d.])%s(?!\.?\d)" % re.escape(old))
            for line in range(start + 1, end):
                if self.lines[line].lstrip().startswith("#"):
                    self.lines[line] = pattern.sub(value, self.lines[line])

    def append_item(self, title, key, item):
        start, end = self.bounds(title)
        index = self.key_line(start, end, key)
        if index is None:
            self.add_key(title, key, item)
            return
        match = re.match(r"^\s*%s\s*=(.*)$" % re.escape(key), self.lines[index])
        rest = match.group(1).strip()
        if rest:
            self.lines[index] = self.lines[index].rstrip() + " " + item
        else:
            last = self.continuation(index, end)
            self.lines.insert(last + 1, "    " + item)
        self.dirty = True

    def remove_item(self, title, key, item):
        start, end = self.bounds(title)
        index = self.key_line(start, end, key)
        if index is None:
            return
        match = re.match(r"^\s*%s\s*=(.*)$" % re.escape(key), self.lines[index])
        rest = match.group(1).strip()
        if rest:
            items = [value for value in rest.split() if value != item]
            self.lines[index] = "%s = %s" % (key, " ".join(items))
        else:
            last = self.continuation(index, end)
            for follow in range(index + 1, last + 1):
                if self.lines[follow].strip() == item:
                    del self.lines[follow]
                    break
        self.dirty = True
        # A comment that lists `VALUE: repository.` loses that fragment. A
        # comment may name the series of a version, for example `3.12` for
        # `3.12.16`.
        start, end = self.bounds(title)
        names = [item]
        series = cr.series_of(item, "minor")
        if series and series != item:
            names.append(series)
        fragments = [re.compile(r"\b%s:[^\n]*?\.(?=\s|$)\s*" % re.escape(name)) for name in names]
        drop = []
        for line in range(start + 1, end):
            if not self.lines[line].lstrip().startswith("#"):
                continue
            for fragment in fragments:
                self.lines[line] = fragment.sub("", self.lines[line])
            if self.lines[line].strip() in ("", "#"):
                drop.append(line)
        for line in reversed(drop):
            del self.lines[line]

    def add_key(self, title, key, value):
        start, end = self.bounds(title)
        last = start
        for index in range(start + 1, end):
            line = self.lines[index]
            if line.strip() and not line.lstrip().startswith("#"):
                last = index
        self.lines.insert(last + 1, "%s = %s" % (key, value))
        self.dirty = True

    def remove_key(self, title, key):
        start, end = self.bounds(title)
        index = self.key_line(start, end, key)
        if index is None:
            return
        last = self.continuation(index, end)
        # The comment block above a key describes that key. Remove it with the
        # key, so it does not describe the next key.
        first = index
        while first - 1 > start and self.lines[first - 1].startswith("#"):
            first -= 1
        del self.lines[first:last + 1]
        self.dirty = True

    def add_version_comment(self, title, value, text):
        """Add `# VALUE: TEXT.` after the last version comment of a section."""
        start, end = self.bounds(title)
        pattern = re.compile(r"^# \S+: ")
        last = None
        for index in range(start + 1, end):
            if pattern.match(self.lines[index]):
                last = index
        if last is None:
            return
        self.lines.insert(last + 1, "# %s: %s" % (value, text))
        self.dirty = True

    def add_section(self, title, body):
        if self.lines and self.lines[-1].strip():
            self.lines.append("")
        self.lines.append("[%s]" % title)
        self.lines.extend(body.split("\n"))
        self.lines.append("")
        self.dirty = True

    def apply(self, edit):
        if edit.op == "append":
            self.append_item(edit.section, edit.key, edit.value)
        elif edit.op == "set":
            self.set_value(edit.section, edit.key, edit.value)
        elif edit.op == "remove":
            self.remove_item(edit.section, edit.key, edit.value)
        elif edit.op == "remove_key":
            self.remove_key(edit.section, edit.key)
        elif edit.op == "comment":
            self.add_version_comment(edit.section, edit.value, edit.detail)
        elif edit.op == "add_section":
            self.add_section(edit.section, edit.value)
        else:
            raise SystemExit("refresh: unknown edit %s" % edit.op)

    def save(self):
        if self.dirty:
            self.path.write_text("\n".join(self.lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Build, publish and tag
# ---------------------------------------------------------------------------


def run(command, cwd=None, check=True):
    print("$ " + " ".join(str(part) for part in command))
    result = subprocess.run(command, cwd=cwd)
    if check and result.returncode != 0:
        raise SystemExit("refresh: %s exited %d" % (command[0], result.returncode))
    return result.returncode


def git(*arguments, check=True, capture=False):
    command = ["git", "-C", str(REPO_ROOT)] + list(arguments)
    if capture:
        return subprocess.run(command, capture_output=True, text=True)
    return run(command, check=check)


def image_tag(sha):
    return "%s:%s" % (IMAGE_NAME, sha)


def pub_main_sha():
    result = subprocess.run(
        ["git", "ls-remote", PUB_GIT, "refs/heads/main"],
        capture_output=True, text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return result.stdout.split()[0]


def workflow_runs(sha):
    """The build workflow runs of one public commit, newest first."""
    request = urllib.request.Request(
        "https://api.github.com/repos/%s/actions/workflows/%s/runs?per_page=40"
        % (PUB_REPO, BUILD_WORKFLOW),
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "ci_runner-refresh",
            **({"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"]}
               if os.environ.get("GITHUB_TOKEN") else {}),
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        data = json.loads(response.read())
    return [run for run in data.get("workflow_runs", []) if run.get("head_sha") == sha]


def wait_for_pub_commit(before, timeout):
    """Wait until the public repository has a commit that is not `before`."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        sha = pub_main_sha()
        if sha and sha != before:
            print("public commit %s" % sha)
            return sha
        time.sleep(20)
    return None


def wait_for_build(sha, timeout):
    """Wait until the public build of one commit succeeds."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            runs = workflow_runs(sha)
        except (urllib.error.URLError, OSError, ValueError) as error:
            print("note: cannot read the build workflow: %s" % error)
            return "unknown"
        for run in runs:
            state = run.get("status"), run.get("conclusion")
            print("build of %s: %s %s" % (sha[:12], state[0], state[1] or ""))
            if state[0] == "completed":
                return state[1] or "unknown"
        time.sleep(30)
    return "timeout"


def update_manifests(sha):
    """Point each ARC scale set at the image of one public commit."""
    changed = []
    pattern = re.compile(r"ci_runner:[0-9a-f]{40}")
    for path in sorted(MANIFESTS.glob("values*.yaml")):
        text = read_text(path)
        new = pattern.sub("ci_runner:" + sha, text)
        if new != text:
            path.write_text(new, encoding="utf-8")
            changed.append(path)
    return changed


def commit_and_push(message):
    # The whole directory: requirements.ini, checksums.json, and a change to
    # this script or to verify.sh goes with them.
    paths = ["custom_images/ci_runner"]
    status = git("status", "--porcelain", "--", *paths, capture=True)
    if not status.stdout.strip():
        print("No change to publish.")
        return False
    git("add", "--", *paths)
    git("commit", "-m", message)
    git("push", "origin", "master")
    return True


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def report(rows):
    order = {"ADD": 0, "BUMP": 1, "UNKNOWN": 2, "CONFLICT": 3, "INFO": 4, "OK": 5, "EXTRA": 6}
    rows = sorted(rows, key=lambda row: (order.get(row.verdict, 9), row.kind, row.value))
    for row in rows:
        print("  %-8s %-22s %-30s %-28s %s" % (
            row.verdict, row.kind, row.value, row.repos, row.note or row.evidence))


def needs_work(rows):
    return any(row.verdict in ("ADD", "BUMP", "UNKNOWN", "CONFLICT") for row in rows)


def prepare(args):
    parser = cr.load_requirements()
    repos, pins = collect_pins(parser)
    only = getattr(args, "only", None)
    if only:
        wanted = set(only)
        repos = [(name, path) for name, path in repos if name in wanted]
        pins = [pin for pin in pins if pin.repo in wanted]
        missing = wanted - {name for name, _ in repos}
        if missing:
            raise SystemExit("refresh: no repository named %s in [repos]." % ", ".join(sorted(missing)))
    if not repos:
        raise SystemExit("refresh: no repository found. See [repos] in requirements.ini.")
    hosted = set()
    if parser.has_section("repos"):
        hosted = set(parser.get("repos", "github_hosted", fallback="").split())
    base = base_packages()
    rows, edits = build_plan(parser, pins, hosted, prune=args.prune, base=base)
    print("Repositories: " + ", ".join(repo for repo, _ in repos))
    if base is None:
        print("note: the base image is not on this machine. apt packages are not compared.")
    return parser, rows, edits


def cmd_detect(args):
    parser, rows, edits = prepare(args)
    report(rows)
    print()
    if not edits:
        print("The image matches the repositories.")
        return 0
    print("%d change(s):" % len(edits))
    for edit in edits:
        print("  " + edit.describe())
    return 1 if needs_work(rows) or edits else 0


def cmd_apply(args):
    parser, rows, edits = prepare(args)
    report(rows)
    print()
    if not edits:
        print("The image matches the repositories. Nothing to change.")
        return 0
    print("%d change(s) to requirements.ini:" % len(edits))
    for edit in edits:
        print("  " + edit.describe())
    if args.dry_run:
        print("Dry run. requirements.ini is unchanged.")
        return 0
    ini = Ini(cr.REQUIREMENTS)
    for edit in edits:
        ini.apply(edit)
    ini.save()
    print("Wrote requirements.ini.")
    if not args.no_lock:
        cr.lock()
    return 0


def cmd_vars(args):
    """Print shell assignments for verify.sh. The versions come from the image."""
    parser = cr.load_requirements()
    state = image_state(parser)

    def emit(name, value):
        print("%s=%s" % (name, shlex.quote(value)))

    emit("NODE_VERSIONS", " ".join(version for _, version, _ in state["node"]))
    emit("PYTHON_VERSIONS", " ".join(version for _, version, _ in state["python"]))
    emit("UV_VERSIONS", " ".join(version for _, version in state["uv"]))
    emit("UV_LATEST", next((version for name, version in state["uv"]
                            if name == state["uv_latest"]), ""))
    emit("UV_PINNED", next((version for name, version in state["uv"]
                            if name != state["uv_latest"]), ""))
    emit("UV_PYTHON", cr.series_of(state["uv_python"], "minor"))
    for name, key in (("bun", "BUN_VERSION"), ("docker-compose", "COMPOSE_VERSION"),
                      ("rclone", "RCLONE_PIN"), ("bats-core", "BATS_VERSION"),
                      ("gh", "GH_VERSION"), ("yq", "YQ_VERSION")):
        emit(key, state["bins"].get(name, (name, ""))[1])
    emit("PLAYWRIGHT_VERSION", state["playwright"])
    emit("PLAYWRIGHT_NODE", state["playwright_node"])
    emit("PLAYWRIGHT_NODE_VERSION",
         next((version for _, version, major in state["node"]
               if major == state["playwright_node"]), ""))
    specs = []
    for toolchain in state["rust_toolchains"]:
        components = state["rust_components"].get(toolchain, state["rust_global_components"])
        targets = ["%s:%s" % (arch, target) if arch else target
                   for arch, target in state["rust_targets"].get(toolchain, [])]
        specs.append("%s|%s|%s" % (toolchain, ",".join(components), ",".join(targets)))
    emit("RUST_SPEC", ";".join(specs))
    emit("RUST_FILE_CHANNEL",
         next((toolchain for toolchain in state["rust_toolchains"]
               if re.fullmatch(r"\d+\.\d+\.\d+", toolchain)), ""))
    return 0


def cmd_lock(args):
    cr.lock(force=args.force)
    return 0


def cmd_build(args):
    image = args.image or "ci_runner:refresh"
    run(["docker", "buildx", "build", "--platform", args.platform, "--load",
         "-t", image, str(HERE)])
    run([str(HERE / "verify.sh"), image, "--platform", args.platform])
    return 0


def cmd_publish(args, message=None):
    if not message:
        message = "chore(ci_runner): refresh the image requirements"
    changed = commit_and_push(message)
    if changed:
        print("Pushed. The sync workflow copies custom_images/ to %s," % PUB_REPO)
        print("and %s builds the image there." % BUILD_WORKFLOW)
    return 0


def cmd_tag(args):
    wait = getattr(args, "wait", 2400)
    sha = getattr(args, "sha", None)
    before = getattr(args, "before", None)
    if not sha:
        if before:
            # The all command captured the public main before its push. Wait
            # for the sync of that push.
            sha = wait_for_pub_commit(before, wait)
        else:
            # A standalone tag uses the newest public commit.
            sha = pub_main_sha()
    if not sha:
        print("No new public commit within %d s. Nothing to tag." % wait)
        return 1
    if getattr(args, "verify_build", True):
        conclusion = wait_for_build(sha, wait)
        if conclusion not in ("success", "unknown"):
            print("The build of %s ended %s. The manifests keep their tag." % (sha[:12], conclusion))
            return 1
    changed = update_manifests(sha)
    if not changed:
        print("The manifests already point at %s." % sha[:12])
        return 0
    print("Updated %d manifest file(s) to %s." % (len(changed), sha[:12]))
    git("add", "--", *[str(path.relative_to(REPO_ROOT)) for path in changed])
    git("commit", "-m", "chore(ci_runner): use the image of %s" % sha[:12])
    git("push", "origin", "master")
    return 0


def cmd_all(args):
    parser, rows, edits = prepare(args)
    report(rows)
    print()
    if edits and not args.dry_run:
        ini = Ini(cr.REQUIREMENTS)
        for edit in edits:
            ini.apply(edit)
        ini.save()
        print("Wrote requirements.ini.")
    elif args.dry_run:
        print("Dry run. requirements.ini is unchanged.")
        for edit in edits:
            print("  " + edit.describe())
        return 0
    else:
        print("The image matches the repositories.")
    if args.bump_upstream:
        run([sys.executable, str(HERE / "ci_runner.py"), "bump", "--all"])
    cr.lock()
    if not args.no_build:
        cmd_build(args)
    if not args.no_publish:
        message = "chore(ci_runner): refresh the image requirements"
        if edits:
            message += "\n\n" + "\n".join("- " + edit.describe().strip() for edit in edits)
        before = pub_main_sha()
        changed = commit_and_push(message)
        if changed:
            print("Pushed. The sync workflow copies custom_images/ to %s," % PUB_REPO)
            print("and %s builds the image there." % BUILD_WORKFLOW)
        if not args.no_tag and changed:
            args.before = before
            return cmd_tag(args)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command")

    def common(target):
        target.add_argument("--prune", action="store_true",
                            help="remove each image value that no repository needs")
        target.add_argument("--dry-run", action="store_true", help="report, change nothing")
        target.add_argument("--only", action="append", metavar="REPO",
                            help="consider only this repository. Repeat for more.")

    detect = sub.add_parser("detect", help="report the drift, change nothing")
    common(detect)
    detect.set_defaults(func=cmd_detect)

    apply_parser = sub.add_parser("apply", help="write the drift to requirements.ini")
    common(apply_parser)
    apply_parser.add_argument("--no-lock", action="store_true", help="do not write checksums.json")
    apply_parser.set_defaults(func=cmd_apply)

    sub.add_parser("vars", help="print shell assignments for verify.sh").set_defaults(func=cmd_vars)

    lock = sub.add_parser("lock", help="write checksums.json")
    lock.add_argument("--force", action="store_true", help="download also unchanged artifacts")
    lock.set_defaults(func=cmd_lock)

    build = sub.add_parser("build", help="build the image and verify it")
    build.add_argument("--image", help="the local tag of the image")
    build.add_argument("--platform", default="linux/amd64")
    build.set_defaults(func=cmd_build)

    publish = sub.add_parser("publish", help="commit and push, which syncs and builds")
    publish.set_defaults(func=cmd_publish)

    tag = sub.add_parser("tag", help="move the manifests to the public image")
    tag.add_argument("--sha", help="the public commit to use")
    tag.add_argument("--before", help="wait until the public main is not this commit")
    tag.add_argument("--wait", type=int, default=2400, help="seconds to wait")
    tag.add_argument("--verify-build", action="store_true", default=True,
                     help="wait until the public build succeeds")
    tag.add_argument("--no-verify-build", dest="verify_build", action="store_false")
    tag.set_defaults(func=cmd_tag)

    all_parser = sub.add_parser("all", help="detect, apply, lock, build, publish, tag")
    common(all_parser)
    all_parser.add_argument("--bump-upstream", action="store_true",
                            help="also run `ci_runner.py bump --all`")
    all_parser.add_argument("--no-build", action="store_true")
    all_parser.add_argument("--no-publish", action="store_true")
    all_parser.add_argument("--no-tag", action="store_true")
    all_parser.add_argument("--image", help="the local tag of the image")
    all_parser.add_argument("--platform", default="linux/amd64")
    all_parser.add_argument("--wait", type=int, default=2400, help="seconds to wait for the build")
    all_parser.add_argument("--verify-build", action="store_true", default=True)
    all_parser.add_argument("--no-verify-build", dest="verify_build", action="store_false")
    all_parser.set_defaults(func=cmd_all)

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
