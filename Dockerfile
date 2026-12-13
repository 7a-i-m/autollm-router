# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

FROM ghcr.io/astral-sh/uv:0.11.28 AS uv
FROM python:3.13-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY LICENSES LICENSES
COPY README.md .
COPY src src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim
LABEL org.opencontainers.image.source="https://github.com/7a-i-m/autollm-router" \
      org.opencontainers.image.licenses="GPL-3.0-only"
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=build /app/.venv .venv
COPY LICENSES LICENSES
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/ready', timeout=2).close()"]
CMD ["uvicorn", "autollm_router.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
