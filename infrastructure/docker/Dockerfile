FROM ghcr.io/astral-sh/uv:0.9-python3.13-trixie-slim AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
COPY pyproject.toml uv.lock ./
COPY packages ./packages
RUN uv sync --locked --no-dev --no-editable --all-packages

FROM python:3.13-slim-trixie
RUN useradd --system --uid 10001 --no-create-home app && install -d -o app -m 700 /var/lib/artifacts
WORKDIR /app
COPY --from=build /app/.venv ./.venv
COPY alembic.ini ./
COPY migrations ./migrations
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER app
EXPOSE 8000 9100
# One image, three roles: this API, `platform-ops worker`, and `alembic upgrade head`.
CMD ["uvicorn", "core_api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
