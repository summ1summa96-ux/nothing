FROM python:3.12-slim-bookworm
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY btc_ai_autotrader.py polymarket_redeem.py snapshot_server.py ./
RUN mkdir -p /app/data
ENV PREDICTOR_URL=https://btc-predictor-dharanidharan.fly.dev
ENV TRADER_STATE_FILE=/app/data/paper_live_state.json
CMD ["python", "-u", "btc_ai_autotrader.py", "--paper"]
