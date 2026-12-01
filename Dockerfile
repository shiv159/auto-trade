FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATABASE_PATH=/data/trader.sqlite3 \
    NICEGUI_STORAGE_PATH=/data/nicegui \
    PORT=8080

WORKDIR /opt/trader
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 trader \
    && mkdir -p /data && chown trader:trader /data

COPY app ./app
COPY strategies ./strategies
USER trader
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)"
CMD ["python", "-m", "app.main"]
