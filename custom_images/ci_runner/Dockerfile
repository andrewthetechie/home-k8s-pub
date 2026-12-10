# syntax=docker/dockerfile:1

# ci_runner: the GitHub Actions runner image for the homelab ARC scale sets,
# with the CI toolchains of six repositories already installed.
#
# requirements.ini lists each requirement and its version. ci_runner.py
# installs them and checks the result. README.md shows how to bump a version,
# how to add a requirement, and how to build and verify the image.
#
# Base: the image that the scale sets run
# (nauvoo-v2/manifests/infra/actions-runner/values*.yaml).
ARG BASE_IMAGE=ghcr.io/falcondev-oss/actions-runner
ARG BASE_TAG=2.338.2
FROM ${BASE_IMAGE}:${BASE_TAG}

# The runner tool cache. Its default location is /home/runner/_work/_tool.
# The pods hide that directory under an emptyDir volume.
ENV RUNNER_TOOL_CACHE=/opt/hostedtoolcache
ENV PATH="/home/runner/.cargo/bin:/home/runner/.bun/bin:${PATH}"
SHELL ["/bin/bash", "-eo", "pipefail", "-c"]

# The three files stay in the image. `ci_runner.py verify` and `ci_runner.py
# list` then work in a running container.
COPY requirements.ini checksums.json ci_runner.py /usr/local/share/ci_runner/

# ---------------------------------------------------------------------------
# One layer for each step. The layer names are in requirements.ini.
# A new entry with the `layer` of a step needs no change here.
# ---------------------------------------------------------------------------

USER root
RUN python3 /usr/local/share/ci_runner/ci_runner.py install apt \
    && mkdir -p "$RUNNER_TOOL_CACHE" && chown runner:runner "$RUNNER_TOOL_CACHE"

USER runner
RUN python3 /usr/local/share/ci_runner/ci_runner.py install node
RUN python3 /usr/local/share/ci_runner/ci_runner.py install python
RUN python3 /usr/local/share/ci_runner/ci_runner.py install uv
RUN python3 /usr/local/share/ci_runner/ci_runner.py install uv-python
RUN python3 /usr/local/share/ci_runner/ci_runner.py install bun
RUN python3 /usr/local/share/ci_runner/ci_runner.py install rust
RUN python3 /usr/local/share/ci_runner/ci_runner.py install cargo-tools
RUN python3 /usr/local/share/ci_runner/ci_runner.py install runner-tools

USER root
RUN python3 /usr/local/share/ci_runner/ci_runner.py install playwright-deps
RUN python3 /usr/local/share/ci_runner/ci_runner.py install system-tools

USER runner
RUN python3 /usr/local/share/ci_runner/ci_runner.py install playwright

# The build stops here when a tool is missing or has the wrong version.
RUN python3 /usr/local/share/ci_runner/ci_runner.py verify

# The base image starts containers as user runner in /home/runner.
USER runner
WORKDIR /home/runner
