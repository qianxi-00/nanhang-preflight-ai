FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.9.18 /uv /usr/local/bin/uv
ENV UV_NO_PROGRESS=1 UV_LINK_MODE=copy UV_NO_CACHE=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim AS runtime
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONPATH="/app" TZ=Asia/Shanghai
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY tools/prune_test_history.py ./tools/prune_test_history.py
COPY tools/migrate_tables_to_icc_ai.py ./tools/migrate_tables_to_icc_ai.py
COPY tools/test_console ./tools/test_console
RUN rm -f /app/tools/test_console/web_test.mjs
COPY docs/静态SOP.json ./docs/静态SOP.json
USER 10001:10001
EXPOSE 8443 18118
CMD ["uvicorn", "preflight_ai.app.v07_api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8443", "--no-access-log"]
