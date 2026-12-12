FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SEARCH_CACHE_PATH=/data/search.sqlite \
    JOBS_DB_PATH=/app/data/jobs.sqlite3

WORKDIR /app

COPY requirements.txt requirements-api.txt ./
RUN pip install --no-cache-dir -r requirements-api.txt

COPY alumni_sync ./alumni_sync
COPY sync_alumni_linkedin.py ./

RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /data /app/data \
    && chown -R appuser:appuser /data /app

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"

CMD ["uvicorn", "alumni_sync.api.app:app", "--host", "0.0.0.0", "--port", "8080"]
