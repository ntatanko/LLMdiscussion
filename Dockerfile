# LLM Discussion — isolated container
# - The server runs as root *inside* the container only to hand each turn to an
#   unprivileged "agent" user (see app/sandbox.py). Capabilities are trimmed in compose.yaml.
# - Model CLIs run as separate unprivileged users (claude: claudeagent, agy: agent)
#   on a read-only per-turn copy of the chat.
FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    DISABLE_AUTOUPDATER=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git bash ripgrep tzdata \
      libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir uv==0.9.29 \
 && git config --system safe.directory '*' \
 && git config --system user.name "LLM Discussion" \
 && git config --system user.email "llm-discussion@localhost"

# One unprivileged user per model CLI, so neither can read the other's login:
#   agent       (1001) runs agy,    HOME /home/agent  (agy login lives in ~/.gemini)
#   claudeagent (1002) runs claude, HOME /home/claude (claude state in ~/.claude)
# Homes are mode 700. The shared group "agents" is only for work/ in full-agent mode.
RUN groupadd --gid 1100 agents \
 && useradd --create-home --uid 1001 --gid agents --shell /bin/bash agent \
 && useradd --create-home --home-dir /home/claude --uid 1002 --gid agents --shell /bin/bash claudeagent
USER agent
WORKDIR /home/agent
RUN curl -fsSL https://antigravity.google/cli/install.sh | bash \
 && mkdir -p /home/agent/.gemini \
 && /home/agent/.local/bin/agy --version
USER claudeagent
WORKDIR /home/claude
RUN curl -fsSL https://claude.ai/install.sh | bash \
 && mkdir -p /home/claude/.claude \
 && /home/claude/.local/bin/claude --version
USER root
RUN chmod 700 /home/agent /home/claude
# each user can only traverse its own home, so each finds only its own CLI on PATH
ENV PATH=/home/claude/.local/bin:/home/agent/.local/bin:$PATH

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY app ./app
COPY web ./web

# /data (chats) is root-only so the agent can't reach the real chat folders;
# /work/turns holds per-turn copies the agent may traverse into.
RUN mkdir -p /data/chats /work/turns \
 && chmod 700 /data \
 && chmod 711 /work /work/turns

ENV LLMD_SANDBOX=1 \
    LLMD_CHATS_DIR=/data/chats \
    LLMD_STAGE_DIR=/work/turns

EXPOSE 8765
CMD ["/app/.venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]
