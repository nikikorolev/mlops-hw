FROM python:3.12.9-slim AS runtime

# uv воспроизводимо устанавливает зависимости из pyproject.toml и uv.lock.
COPY --from=ghcr.io/astral-sh/uv:0.12.15 /uv /uvx /usr/local/bin/

WORKDIR /app
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:$PATH"

# Сначала устанавливаем зависимости без проекта для повторного использования кеша.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

# Код приложения и файлы под контролем версий.
COPY nimbus ./nimbus
COPY conf ./conf
COPY data ./data
COPY prompts ./prompts
COPY Dockerfile compose.yaml ./
RUN uv sync --frozen --no-dev

CMD ["sh", "-c", "python -m nimbus.migrate && exec uvicorn nimbus.api.agent:app --host 0.0.0.0 --port 8000"]

FROM runtime AS test
RUN uv sync --frozen
COPY tests ./tests
