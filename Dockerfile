FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9.18 /uv /usr/local/bin/uv
ENV UV_NO_PROGRESS=1 UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONPATH="/app"
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
COPY tools/prune_test_history.py ./tools/prune_test_history.py
COPY tools/test_console ./tools/test_console
COPY docs/静态SOP.json ./docs/静态SOP.json
RUN uv sync --locked --no-dev --no-editable
USER 10001:10001
EXPOSE 8443 18118
CMD ["uvicorn", "preflight_ai.app.v07_api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8443", "--no-access-log"]
