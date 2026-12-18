# The A/A test bed image: pi and the task toolchain, with no credential.
# docs/superpowers/specs/2026-12-18-aa-testbed-pi-container-design.md
FROM node:24-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8

RUN apt-get update \
  && apt-get install -y --no-install-recommends bash bubblewrap ca-certificates git python3 ripgrep \
  && rm -rf /var/lib/apt/lists/*

ARG PI_VERSION=1.10.0
RUN npm install -g --ignore-scripts @earendil-works/pi-coding-agent@${PI_VERSION} \
  && npm cache clean --force

COPY pi-agent /opt/testbed/pi-agent
COPY testbed-pi /usr/local/bin/testbed-pi
RUN useradd --create-home --uid 10001 agent
USER agent
WORKDIR /work/repo
