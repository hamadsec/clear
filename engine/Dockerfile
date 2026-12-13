FROM python:3.14.11-slim-trixie AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PATH="/opt/venv/bin:$PATH"
RUN apt-get update \
    && apt-get install -y --no-install-recommends age \
    && rm -rf /var/lib/apt/lists/* \
    && age --version
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
RUN useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin clear \
    && mkdir -p /data/holdings /data/locked /data/index /data/inbox /data/audit /data/ops \
        /data/connector-secrets /data/backup-scratch /source /reports \
    && chown -R 10001:10001 /data /source /reports
WORKDIR /app
COPY engine/pyproject.toml engine/uv.lock ./

FROM base AS dev
RUN uv sync --frozen --no-install-project
USER 10001

FROM base AS runtime
RUN uv sync --frozen --no-dev --no-install-project
COPY engine/src ./src
RUN uv pip install --python /opt/venv/bin/python --no-deps . \
    && rm -rf /app/src
USER 10001
ENTRYPOINT ["python", "-m", "clear"]
