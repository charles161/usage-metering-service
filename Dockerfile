FROM python:3.12-slim AS base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH
RUN pip install --no-cache-dir uv==0.11.2
WORKDIR /srv
COPY pyproject.toml uv.lock ./

# Production image: runtime dependencies and application code only.
FROM base AS runtime
RUN uv sync --frozen --no-dev --no-cache
COPY app app
COPY sql sql
RUN useradd --system --no-create-home api
USER api
EXPOSE 8000
CMD ["sh", "-c", "python -m app.migrate && exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --workers ${WEB_CONCURRENCY:-4}"]

# Tooling image: tests, linters, seeder and benchmark. Never started by `docker compose up`.
FROM base AS tools
RUN uv sync --frozen --no-cache
COPY . .
