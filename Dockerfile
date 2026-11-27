# Blenku: one process, SQLite on a volume mounted at /data.
FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    BLENKU_DB=/data/blenku.db BLENKU_HOST=0.0.0.0
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY blenku ./blenku
EXPOSE 8080
CMD [".venv/bin/python", "-m", "blenku"]
