FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev

FROM python:3.13-slim
RUN useradd --create-home --uid 1000 teky
WORKDIR /app
COPY --from=build --chown=teky:teky /app /app
COPY --chown=teky:teky alembic.ini ./
COPY --chown=teky:teky migrations ./migrations
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER teky
EXPOSE 8000
CMD ["uvicorn", "teky.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
