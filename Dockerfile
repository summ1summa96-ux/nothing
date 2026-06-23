# Live dashboard + Binance streams + hourly full retrain (see docker/entrypoint.sh)
FROM python:3.12-slim-bookworm

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

RUN chmod +x docker/entrypoint.sh

ENV PYTHONUNBUFFERED=1 \
    MODEL_RELOAD_INTERVAL_S=180 \
    AUTO_RETRAIN_INTERVAL_S=3600 \
    FAST_RETRAIN=0 \
    RETRAIN_FORCE_DOWNLOAD=1 \
    RETRAIN_SKIP_PATTERN=0

EXPOSE 5003

# Railway / Render set PORT at runtime; default matches local compose.
ENV PORT=5003

HEALTHCHECK --interval=45s --timeout=8s --start-period=120s --retries=3 \
    CMD python -c "import os,socket,urllib.request;p=int(os.environ.get('PORT','5003'));urllib.request.urlopen(f'http://127.0.0.1:{p}/api/status',timeout=5)"

ENTRYPOINT ["/app/docker/entrypoint.sh"]
