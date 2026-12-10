# LLM Discussion — isolated container
# - The server runs as root *inside* the container only to hand each turn to an
#   unprivileged "agent" user (see app/sandbox.py). Capabilities are trimmed in compose.yaml.
# - Model CLIs (claude, agy) run as "agent" on a read-only per-turn copy of the chat.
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

# Unprivileged user that runs the model CLIs. Its config dirs become volumes for logins.
RUN useradd --create-home --uid 1001 --shell /bin/bash agent
USER agent
WORKDIR /home/agent
RUN curl -fsSL https://claude.ai/install.sh | bash \
 && curl -fsSL https://antigravity.google/cli/install.sh | bash \
 && mkdir -p /home/agent/.gemini /home/agent/.claude \
 && /home/agent/.local/bin/claude --version \
 && /home/agent/.local/bin/agy --version
USER root
ENV PATH=/home/agent/.local/bin:$PATH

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
