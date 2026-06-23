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

    state = {
        "live_predictor": None,
        "ws_client": None,
        "orderbook_recorder": None,
        "tape_recorder": None,
        "boot_status": "starting",
    }

    import threading

    dash_thread = threading.Thread(
        target=run_dashboard,
        args=(state,),
        name="dashboard",
        daemon=False,
    )
    dash_thread.start()
    log.info(
        "Dashboard starting on http://localhost:%d (predictor still booting…)",
        config.DASHBOARD_PORT,
    )

    log.info("Starting orderbook recorder…")
    ob = OrderbookRecorder()
    ob.start()
    state["orderbook_recorder"] = ob

    log.info("Starting aggressive-trade tape recorder…")
    tape = TapeRecorder()
    state["tape_recorder"] = tape

    log.info("Starting live predictor…")
    lp = LivePredictor(orderbook_recorder=ob, tape_recorder=tape)
    state["live_predictor"] = lp
    lp.start()

    log.info("Starting Binance websocket…")
    ws = BinanceWS(
        on_kline_1s=lp.on_kline_1s,
        on_depth=ob.on_depth,
        on_agg_trade=tape.on_agg_trade,
    )
    ws.start()
    state["ws_client"] = ws

    log.info("Warming predictor history (WS already live)…")
    lp.bootstrap_history_from_parquet()
    lp.bootstrap_current_candle_buffer()
    state["boot_status"] = "ready"
    log.info("All services ready")

    def shutdown(*_):
        log.info("Shutting down…")
        ws.stop()
        lp.stop()
        ob.stop()
        time.sleep(0.5)
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    dash_thread.join()


if __name__ == "__main__":
    main()
