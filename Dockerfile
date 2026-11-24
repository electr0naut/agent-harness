FROM node:22-bookworm-slim AS node

FROM python:3.12-slim-bookworm

ARG CLAUDE_CODE_VERSION=latest
ARG INSTALL_CODEX=false
ARG INSTALL_GEMINI=false

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ripgrep curl ca-certificates jq \
    && rm -rf /var/lib/apt/lists/*

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

RUN if [ "$INSTALL_CODEX" = "true" ]; then npm install -g @openai/codex; fi \
    && if [ "$INSTALL_GEMINI" = "true" ]; then npm install -g @google/gemini-cli; fi

RUN pip install --no-cache-dir "pytest>=8" "ruff>=0.6"

RUN useradd --create-home --uid 1000 harness \
    && mkdir -p /work /ledger /harness \
    && chown harness:harness /work /ledger /harness
USER harness
RUN curl -fsSL https://claude.ai/install.sh | bash -s "$CLAUDE_CODE_VERSION" \
    && git config --global --add safe.directory '*' \
    && git config --global user.name "agent-harness" \
    && git config --global user.email "agent-harness@localhost"
ENV PATH="/home/harness/.local/bin:${PATH}" \
    PYTHONPATH="/harness/src"

WORKDIR /harness
CMD ["bash"]
