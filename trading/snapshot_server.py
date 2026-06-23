"""Tiny read-only HTTP snapshot for dashboard (collateral + bot trades)."""
from __future__ import annotations

import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

log = logging.getLogger(__name__)

_SNAPSHOT: dict[str, Any] = {
    "collateral_usdc": None,
    "open_trades": [],
    "last_trade": None,
    "ts": None,
}


def update_snapshot(data: dict[str, Any]) -> None:
    _SNAPSHOT.update(data)


def get_snapshot() -> dict[str, Any]:
    return dict(_SNAPSHOT)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        pass

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path == "/":
            body = json.dumps(
                {
                    "service": "btc-ai-trader-sum1",
                    "status": "running",
                    "snapshot": "/api/snapshot",
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
            return
        if path not in ("/api/snapshot", "/api/portfolio-snapshot"):
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(get_snapshot()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def start_snapshot_server() -> None:
    if os.environ.get("TRADER_SNAPSHOT_HTTP", "1").strip() in ("0", "false", "no"):
        return
    port = int(os.environ.get("TRADER_SNAPSHOT_PORT", "8080"))
    host = os.environ.get("TRADER_SNAPSHOT_HOST", "0.0.0.0")

    def run() -> None:
        server = HTTPServer((host, port), _Handler)
        log.info("Trader snapshot HTTP on %s:%d/api/snapshot", host, port)
        server.serve_forever()

    t = threading.Thread(target=run, daemon=True, name="snapshot-http")
    t.start()
