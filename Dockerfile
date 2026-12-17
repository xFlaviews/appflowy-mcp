# Remote (HTTP + OAuth) mode of the AppFlowy MCP server. See remote.py and README "Remote mode".
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY server.py remote.py ./
RUN useradd -r -u 10001 mcp && mkdir /data && chown mcp /data
USER mcp
ENV APPFLOWY_MCP_TRANSPORT=http APPFLOWY_ENV_FILE=/dev/null MCP_STORE=/data/store.enc PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["/app/.venv/bin/python", "server.py"]
