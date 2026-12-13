# AeroFuel IQ Production Dockerfile
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py admin_insights.py fbo_admin.py ./
COPY aerofuel ./aerofuel
COPY templates ./templates
COPY static ./static

ENV PORT=5009
ENV AEROFUEL_DATA_DIR=/app/data
ENV PYTHONUNBUFFERED=1

EXPOSE 5009

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"5009\")}/api/health', timeout=3)"

CMD ["sh", "-c", "gunicorn -w 2 --threads 8 --timeout 120 -b 0.0.0.0:${PORT:-5009} app:app"]
