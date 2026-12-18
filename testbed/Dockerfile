# The A/A test bed image: pi, the task toolchain and the hippo_brain relay, with no
# credential. Build it from the repo root:
#   docker build -t hippo-testbed:dev -f testbed/Dockerfile .
# docs/superpowers/specs/2026-12-18-aa-testbed-pi-container-design.md
FROM node:24-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS node
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.15-slim-bookworm@sha256:703fe652e2a2e47adbeaad9e7513221004a80f013c7c2e01a5ddccf2854c43cc

RUN apt-get update \
  && apt-get install -y --no-install-recommends bash bubblewrap ca-certificates git ripgrep \
  && rm -rf /var/lib/apt/lists/*

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm

ARG PI_VERSION=1.10.0
RUN npm install -g --ignore-scripts @earendil-works/pi-coding-agent@${PI_VERSION} \
  && npm cache clean --force

# The relay and, in the treatment arm, hippo-mcp run from this environment. It is not on
# the agent's PATH.
COPY --from=uv /uv /usr/local/bin/uv
COPY brain/pyproject.toml brain/uv.lock /opt/hippo/brain/
COPY brain/src /opt/hippo/brain/src
# The wheel force-includes this fixture.
COPY brain/tests/eval_questions.json /opt/hippo/brain/tests/eval_questions.json
RUN UV_PROJECT_ENVIRONMENT=/opt/hippo/venv UV_PYTHON_DOWNLOADS=never \
  uv sync --frozen --no-dev --no-editable --project /opt/hippo/brain \
  && rm -rf /root/.cache/uv

COPY testbed/pi-agent /opt/testbed/pi-agent
COPY testbed/testbed-pi /usr/local/bin/testbed-pi
RUN useradd --create-home --uid 10001 agent
USER agent
WORKDIR /work/repo
