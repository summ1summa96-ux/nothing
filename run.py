"""Main entry-point.

Starts:
  - SQLite (init schema if needed)
  - Binance websocket client
  - Orderbook recorder
  - Live predictor
  - Flask dashboard on http://localhost:5003

Run with:
    python run.py
Stop with Ctrl-C.

To keep the dashboard and live loop running after you quit Cursor or close
the integrated terminal, start detached instead:
    ./scripts/run_daemon.sh
or install a macOS LaunchAgent (survives reboot):
    ./scripts/install_launch_agent.sh
"""
from __future__ import annotations

import logging
import signal
import sys
import time

import config
import db
from dashboard.app import run as run_dashboard
from live.live_predictor import LivePredictor
from live.orderbook_recorder import OrderbookRecorder
from live.tape_recorder import TapeRecorder
from live.ws_client import BinanceWS


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    log = logging.getLogger("run")

    log.info("Initialising database…")
    db.init_db()

    log.info("Starting orderbook recorder…")
    ob = OrderbookRecorder()
    ob.start()

    log.info("Starting aggressive-trade tape recorder…")
    tape = TapeRecorder()

    log.info("Starting live predictor…")
    lp = LivePredictor(orderbook_recorder=ob, tape_recorder=tape)
    lp.bootstrap_history_from_parquet()
    lp.start()

    log.info("Starting Binance websocket…")
    ws = BinanceWS(
        on_kline_1s=lp.on_kline_1s,
        on_depth=ob.on_depth,
        on_agg_trade=tape.on_agg_trade,
    )
    ws.start()

    state = {
        "live_predictor": lp,
        "ws_client": ws,
        "orderbook_recorder": ob,
        "tape_recorder": tape,
    }

    def shutdown(*_):
        log.info("Shutting down…")
        ws.stop()
        lp.stop()
        ob.stop()
        time.sleep(0.5)
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    log.info("Starting dashboard on http://localhost:%d", config.DASHBOARD_PORT)
    # This blocks the main thread (Flask dev server).
    run_dashboard(state)


if __name__ == "__main__":
    main()
