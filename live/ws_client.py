"""Binance websocket client.

Subscribes to:
  - btcusdt@kline_1s     → 1-second OHLCV stream
  - btcusdt@depth20@100ms → top-20 orderbook levels every 100ms
  - btcusdt@aggTrade     → aggregated trades

Dispatches messages to registered callbacks. Auto-reconnects with backoff.
Threaded so other components (predictor, dashboard) can run concurrently.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Callable

try:
    import websocket  # websocket-client package
except ImportError:  # pragma: no cover
    websocket = None

import config

log = logging.getLogger(__name__)


# Callback signatures:
#   on_kline_1s(payload: dict)
#   on_depth(payload: dict)
#   on_agg_trade(payload: dict)


class BinanceWS:
    def __init__(self,
                 on_kline_1s: Callable[[dict], None] | None = None,
                 on_depth: Callable[[dict], None] | None = None,
                 on_agg_trade: Callable[[dict], None] | None = None):
        if websocket is None:
            raise RuntimeError("Install websocket-client: pip install websocket-client")
        self.on_kline_1s = on_kline_1s
        self.on_depth = on_depth
        self.on_agg_trade = on_agg_trade
        self.ws: websocket.WebSocketApp | None = None
        self.thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.last_msg_ts: float = 0.0
        self.connected: bool = False

    @property
    def stream_url(self) -> str:
        streams = "/".join(config.WS_STREAMS)
        return f"{config.BINANCE_WS_BASE}?streams={streams}"

    def start(self):
        self._stop.clear()
        if not self.thread or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._run, daemon=True, name="binance-ws")
            self.thread.start()
        if not self._watchdog_thread or not self._watchdog_thread.is_alive():
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop, daemon=True, name="binance-ws-watchdog"
            )
            self._watchdog_thread.start()

    def stop(self):
        self._stop.set()
        try:
            if self.ws:
                self.ws.close()
        except Exception:  # noqa: BLE001
            pass

    def _run(self):
        while not self._stop.is_set():
            try:
                self.ws = websocket.WebSocketApp(
                    self.stream_url,
                    on_open=self._on_open,
                    on_message=self._on_message,
                    on_error=self._on_error,
                    on_close=self._on_close,
                )
                self.ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as e:  # noqa: BLE001
                log.exception("WS crashed: %s", e)
            self.connected = False
            if self._stop.is_set():
                break
            log.info("Reconnecting WS in %ds...", config.WS_RECONNECT_DELAY_S)
            time.sleep(config.WS_RECONNECT_DELAY_S)

    def _watchdog_loop(self):
        """Force-close zombie sockets that stop delivering frames."""
        while not self._stop.wait(timeout=12):
            if self._stop.is_set():
                break
            silent = (
                self.connected
                and self.ws is not None
                and (time.time() - self.last_msg_ts) > float(config.HEARTBEAT_TIMEOUT_S)
            )
            if silent:
                stale_s = time.time() - self.last_msg_ts
                log.warning(
                    "WS watchdog: silent %.0fs while marked connected — forcing reconnect",
                    stale_s,
                )
                self.connected = False
                sock = self.ws
                self.ws = None
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:  # noqa: BLE001
                        pass

    # ---- WS handlers ---------------------------------------------------

    def _on_open(self, ws):
        log.info("WS connected: %s", self.stream_url)
        self.connected = True
        self.last_msg_ts = time.time()

    def _on_close(self, ws, code, reason):
        log.warning("WS closed: %s %s", code, reason)
        self.connected = False

    def _on_error(self, ws, err):
        log.warning("WS error: %s", err)
        self.connected = False

    def _on_message(self, ws, message: str):
        self.last_msg_ts = time.time()
        try:
            msg = json.loads(message)
        except json.JSONDecodeError:
            return

        stream = msg.get("stream", "") or ""
        data = msg.get("data", {})

        # Combined-stream names look like "btcusdt@kline_1s" or "btcusdt@depth20@100ms".
        # Route by the segment after the first "@", not loose substring checks.
        parts = stream.split("@") if stream else []
        topic = parts[1] if len(parts) > 1 else ""

        try:
            if topic == "kline_1s" and self.on_kline_1s:
                self.on_kline_1s(data)
            elif topic.startswith("depth") and self.on_depth:
                self.on_depth(data)
            elif topic == "aggTrade" and self.on_agg_trade:
                self.on_agg_trade(data)
            elif stream and not topic:
                log.debug("WS unknown stream shape: %r", stream)
        except Exception as e:  # noqa: BLE001
            log.exception("Callback failed for %s: %s", stream, e)

    def healthy(self) -> bool:
        if self.last_msg_ts <= 0:
            return False
        return (time.time() - self.last_msg_ts) < float(config.HEARTBEAT_TIMEOUT_S)
