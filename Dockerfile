# syntax=docker/dockerfile:1

FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN useradd --create-home --uid 10001 gabagool \
    && mkdir -p /data \
    && chown -R gabagool:gabagool /app /data

USER gabagool

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=3000 \
    POLY_DATA_DIR=/data \
    POLY_DRY_RUN=true \
    NEX_ENABLED=off \
    NEX_TAKER_HOLD_MS=100 \
    NEX_CTF_SPENDER_APPROVED=off

VOLUME ["/data"]
EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-3000}/health" || exit 1

CMD ["python", "-m", "src.main"]
