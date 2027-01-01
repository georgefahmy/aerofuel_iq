# AvGas Map Production Dockerfile
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PORT=5009
ENV AEROFUEL_DATA_DIR=/app/data

RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --shell /usr/sbin/nologin --create-home appuser

WORKDIR /app

COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY --chown=appuser:appuser app.py admin_insights.py fbo_admin.py warmer_worker.py ./
COPY --chown=appuser:appuser aerofuel ./aerofuel
COPY --chown=appuser:appuser templates ./templates
COPY --chown=appuser:appuser static ./static

RUN mkdir -p /app/data && chown -R appuser:appuser /app

USER appuser

EXPOSE 5009

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"5009\")}/api/health', timeout=3)"

CMD ["sh", "-c", "umask 077 && exec gunicorn --no-control-socket -w 2 --threads 8 --timeout 60 --graceful-timeout 30 --max-requests 1000 --max-requests-jitter 100 --limit-request-line 4094 --limit-request-fields 50 --limit-request-field_size 8190 --forwarded-allow-ips=\"127.0.0.1,::1,172.16.0.0/12\" --logger-class aerofuel.gunicorn_logger.RedactingGunicornLogger --access-logfile - --error-logfile - -b 0.0.0.0:${PORT:-5009} app:app"]
