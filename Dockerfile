# syntax=docker/dockerfile:1.7

FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.6 /uv /uvx /usr/local/bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
COPY configs ./configs
RUN uv sync --locked --no-dev

FROM python:3.12-slim AS runtime

RUN groupadd --system --gid 10001 llmgateway \
    && useradd --system --uid 10001 --gid llmgateway --home-dir /app --shell /usr/sbin/nologin llmgateway

WORKDIR /app

COPY --from=builder --chown=llmgateway:llmgateway /app/.venv /app/.venv
COPY --from=builder --chown=llmgateway:llmgateway /app/src /app/src
COPY --from=builder --chown=llmgateway:llmgateway /app/configs /app/configs
COPY --from=builder --chown=llmgateway:llmgateway /app/pyproject.toml /app/pyproject.toml

RUN mkdir -p /app/runtime/logs && chown -R llmgateway:llmgateway /app/runtime

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER llmgateway

EXPOSE 9000

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; resp = urllib.request.urlopen('http://127.0.0.1:9000/api/health', timeout=3); sys.exit(0 if 200 <= resp.status < 300 else 1)"]

ENTRYPOINT ["llmgateway"]
CMD ["serve", "--config", "configs/gateway_local_mock.yaml", "--host", "0.0.0.0", "--port", "9000"]
