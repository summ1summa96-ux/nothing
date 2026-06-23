"""Flask dashboard on http://localhost:5003.

Endpoints:
  /                       index.html
  /api/status             current predictor + WS health + pattern_memory stats
  /api/performance        rolling accuracy
  /api/predictions        recent predictions
  /api/orderbook          latest orderbook snapshot
  /api/failures           recent failure-mode logs (with headline + parsed diffs)
  /api/candle_insight     latest close vs previous: biggest feature moves + memory
  /api/feature_importance feature importance from training
  /api/backtest_report    last training run's backtest
  /api/polymarket/portfolio  Polymarket wallet: positions, activity, cash (read-only)
  /api/paper-scalp           Cloud paper scalp-loop results ($100 bankroll)
  /api/paper-scalp-ingest    POST from Fly paper bot
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import time
from pathlib import Path

from flask import Flask, jsonify, render_template, request
from flask_cors import CORS

import config
import db
from live.rest_quote import fetch_spot_price
from live.live_predictor import candle_open_for_ms

log = logging.getLogger(__name__)

_rest_price_cache: dict = {"price": None, "ts": 0.0}
_REST_PRICE_TTL_S = 3.0
_status_cache: dict = {"payload": None, "ts": 0.0}
_STATUS_CACHE_TTL_S = float(os.environ.get("STATUS_CACHE_TTL_S", "2.0"))


def _cached_rest_price(symbol: str) -> float | None:
    now = time.time()
    if (
        _rest_price_cache["price"] is not None
        and now - float(_rest_price_cache["ts"]) < _REST_PRICE_TTL_S
    ):
        return float(_rest_price_cache["price"])
    p = fetch_spot_price(symbol)
    if p is not None:
        _rest_price_cache["price"] = p
        _rest_price_cache["ts"] = now
    return p


def _parse_features_json(raw: str | None) -> dict:
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _summarize_prediction_row(r: dict) -> dict:
    feats = _parse_features_json(r.get("features_json"))
    main_p = feats.pop("_main_proba_up", None)
    return {
        "candle_open_ms": r.get("candle_open_ms"),
        "pred_dir": r.get("pred_dir"),
        "actual_dir": r.get("actual_dir"),
        "correct": r.get("correct"),
        "pred_proba": r.get("pred_proba"),
        "main_proba_up": float(main_p) if main_p is not None else None,
        "open_price": r.get("open_price"),
        "close_price": r.get("close_price"),
        "confidence": r.get("confidence"),
    }


def _feature_deltas_between_candles(prev_row: dict, curr_row: dict,
                                     top_n: int = 16) -> list[dict]:
    pf = _parse_features_json(prev_row.get("features_json"))
    cf = _parse_features_json(curr_row.get("features_json"))
    deltas: list[dict] = []
    for k in set(pf) & set(cf):
        if str(k).startswith("_"):
            continue
        try:
            a = float(pf[k])
            b = float(cf[k])
        except (TypeError, ValueError):
            continue
        if math.isnan(a) or math.isnan(b) or math.isinf(a) or math.isinf(b):
            continue
        d = b - a
        if abs(d) < 1e-14:
            continue
        deltas.append({"feature": k, "previous": a, "current": b, "delta": d})
    deltas.sort(key=lambda x: abs(x["delta"]), reverse=True)
    return deltas[:top_n]


def create_app(state) -> Flask:
    """`state` is a dict with `live_predictor`, `ws_client`, `orderbook_recorder`."""
    app = Flask(__name__,
                template_folder=str(Path(__file__).parent / "templates"),
                static_folder=str(Path(__file__).parent / "static"))
    CORS(app)

    @app.route("/")
    def index():
        return render_template("index.html",
                                symbol=config.SYMBOL,
                                port=config.DASHBOARD_PORT)

    @app.route("/api/health")
    def api_health():
        return jsonify({"ok": True, "boot_status": state.get("boot_status", "ready")})

    @app.route("/api/status")
    def api_status():
        now = time.time()
        if (
            _status_cache.get("payload") is not None
            and now - float(_status_cache.get("ts") or 0) < _STATUS_CACHE_TTL_S
        ):
            return jsonify(_status_cache["payload"])

        lp = state.get("live_predictor")
        ws = state.get("ws_client")
        ob = state.get("orderbook_recorder")
        boot = state.get("boot_status", "ready")
        now_ms = int(time.time() * 1000)
        if lp:
            out = lp.status()
        else:
            cur = candle_open_for_ms(now_ms)
            model_path = config.MODELS_DIR / "lgbm_main.txt"
            out = {
                "booting": True,
                "boot_status": boot,
                "now_ms": now_ms,
                "current_candle_open_ms": cur,
                "seconds_into_candle": (now_ms - cur) // 1000,
                "buffered_seconds": 0,
                "predicted_this_candle": False,
                "latest_price": None,
                "model_ready": model_path.exists(),
                "model_version": "loading" if model_path.exists() else "",
                "closed_history_len": 0,
            }
        ob_live = ob.summary_for_api() if ob else None
        ob_age = None
        if ob_live and ob_live.get("ts_ms") is not None:
            try:
                ob_age = max(0, now_ms - int(ob_live["ts_ms"]))
            except (TypeError, ValueError):
                ob_age = None
        ws_ok = bool(ws and ws.healthy())
        ws_connected = bool(ws and ws.connected)
        ws_age_s = (
            int(time.time() - ws.last_msg_ts) if ws and ws.last_msg_ts else None
        )
        if boot != "ready":
            ws_status = "booting"
        elif ws is None:
            ws_status = "starting"
        elif ws_ok:
            ws_status = "live"
        elif ws_connected:
            ws_status = "stale"
        elif ws_age_s is None or ws_age_s < 90:
            ws_status = "reconnecting"
        else:
            ws_status = "down"
        price_age_ms = None
        if lp and getattr(lp, "latest_price_ts", None):
            try:
                price_age_ms = max(0, now_ms - int(lp.latest_price_ts))
            except (TypeError, ValueError):
                price_age_ms = None

        need_rest_quote = (
            not ws_ok
            or lp is None
            or lp.latest_price is None
            or price_age_ms is None
            or price_age_ms > 45_000
        )
        rest_px = _cached_rest_price(config.SYMBOL) if need_rest_quote else None

        display_price = float(lp.latest_price) if lp and lp.latest_price is not None else None
        display_src = "websocket"
        if rest_px is not None:
            display_price = rest_px
            display_src = "binance_rest"
        elif not ws_ok and display_price is not None:
            display_src = "websocket_stale_cache"

        out.update({
            "boot_status": boot,
            "ws_status": ws_status,
            "ws_healthy": ws_ok,
            "ws_connected": ws_connected,
            "ws_last_msg_age_s": ws_age_s,
            "orderbook_latest": ob_live,
            "orderbook_ready": bool(ob_live),
            "orderbook_age_ms": ob_age,
            "latest_price_age_ms": price_age_ms,
            "latest_price_display": display_price,
            "latest_price_display_source": display_src,
        })
        _status_cache["payload"] = out
        _status_cache["ts"] = time.time()
        return jsonify(out)

    @app.route("/api/performance")
    def api_performance():
        try:
            return jsonify(db.performance_summary())
        except sqlite3.DatabaseError as e:
            log.warning("performance_summary failed: %s", e)
            empty = {"last_50": {"total": 0, "correct": 0, "accuracy": 0},
                     "last_200": {"total": 0, "correct": 0, "accuracy": 0},
                     "last_1000": {"total": 0, "correct": 0, "accuracy": 0}}
            return jsonify(empty)

    @app.route("/api/predictions")
    def api_predictions():
        try:
            rows = db.recent_predictions(50)
        except sqlite3.DatabaseError as e:
            log.warning("recent_predictions failed: %s", e)
            rows = []
        # Trim features_json out of the list view to keep payload small
        for r in rows:
            r.pop("features_json", None)
        return jsonify(rows)

    @app.route("/api/prediction/<int:candle_open_ms>")
    def api_prediction_detail(candle_open_ms):
        with db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM predictions WHERE candle_open_ms = ?",
                (candle_open_ms,)
            ).fetchone()
            return jsonify(dict(r) if r else {})

    @app.route("/api/orderbook")
    def api_orderbook():
        """Prefer in-memory book (100ms WS) over SQLite (1 Hz) so UI is never stale."""
        ob = state.get("orderbook_recorder")
        live = ob.summary_for_api() if ob else None
        if live:
            live = dict(live)
            live["source"] = "live"
            return jsonify(live)
        db_row = db.latest_orderbook()
        if db_row:
            d = dict(db_row)
            d["source"] = "database"
            return jsonify(d)
        return jsonify({})

    @app.route("/api/failures")
    def api_failures():
        rows = db.recent_failures(25)
        for r in rows:
            diffs: dict = {}
            try:
                diffs = json.loads(r.get("feature_diffs") or "{}")
            except Exception:  # noqa: BLE001
                pass
            r["feature_diffs_parsed"] = diffs
            try:
                pd = int(r.get("pred_dir", 0))
                ad = int(r.get("actual_dir", 0))
            except (TypeError, ValueError):
                pd, ad = 0, 0
            ranked = sorted(
                diffs.items(),
                key=lambda kv: abs(kv[1].get("delta", 0) if isinstance(kv[1], dict) else 0),
                reverse=True,
            )[:5]
            top_names = [k for k, _ in ranked]
            tail = ", ".join(top_names) if top_names else "see table below"
            r["headline"] = (
                f"Wrong call: predicted {'UP' if pd else 'DOWN'}, "
                f"market closed {'UP' if ad else 'DOWN'}. "
                f"Largest deviations vs avg of recent correct trades: {tail}."
            )
        return jsonify(rows)

    @app.route("/api/candle_insight")
    def api_candle_insight():
        lp = state.get("live_predictor")
        out: dict = {
            "pattern_memory": lp.pattern_memory.status() if lp else {},
        }
        rows = db.last_finalized_predictions(2)
        if not rows:
            out["ready"] = False
            out["message"] = "No finalized candles with stored features yet."
            out["latest_candle"] = None
            out["feature_deltas_vs_prev"] = []
            return jsonify(out)
        if len(rows) == 1:
            out["ready"] = False
            out["message"] = "One closed candle only — deltas appear after the next close."
            out["latest_candle"] = _summarize_prediction_row(rows[0])
            out["feature_deltas_vs_prev"] = []
            return jsonify(out)
        curr, prev = rows[0], rows[1]
        out["ready"] = True
        out["message"] = ""
        out["latest_candle"] = _summarize_prediction_row(curr)
        out["previous_candle"] = _summarize_prediction_row(prev)
        out["feature_deltas_vs_prev"] = _feature_deltas_between_candles(prev, curr)
        return jsonify(out)

    @app.route("/api/feature_importance")
    def api_feature_importance():
        p = config.MODELS_DIR / "feature_importance.json"
        if not p.exists():
            return jsonify([])
        data = json.loads(p.read_text())
        return jsonify(data[:30])  # top 30

    @app.route("/api/backtest_report")
    def api_backtest_report():
        p = config.MODELS_DIR / "backtest_report.json"
        if not p.exists():
            return jsonify({"error": "No backtest report yet — run training."})
        return jsonify(json.loads(p.read_text()))

    @app.route("/api/polymarket/portfolio")
    def api_polymarket_portfolio():
        from .polymarket_portfolio import build_portfolio_payload

        return jsonify(build_portfolio_payload())

    @app.route("/api/trader-snapshot-ingest", methods=["POST"])
    def api_trader_snapshot_ingest():
        """Live bot pushes CLOB cash + round-trips (from btc-ai-trader-dharan)."""
        import os

        from .polymarket_portfolio import ingest_trader_snapshot

        secret = os.environ.get("TRADER_SNAPSHOT_SECRET", "").strip()
        if secret:
            got = request.headers.get("X-Trader-Snapshot-Secret", "")
            if got != secret:
                return jsonify({"ok": False, "error": "unauthorized"}), 401
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"ok": False, "error": "expected JSON object"}), 400
        ingest_trader_snapshot(body)
        return jsonify({"ok": True})

    @app.route("/api/live-trader")
    def api_live_trader():
        from .live_trader_store import get_live_trader_dashboard

        return jsonify(get_live_trader_dashboard())

    @app.route("/api/paper-scalp")
    def api_paper_scalp():
        from .paper_scalp_store import get_paper_scalp_dashboard

        return jsonify(get_paper_scalp_dashboard())

    @app.route("/api/paper-scalp-ingest", methods=["POST"])
    def api_paper_scalp_ingest():
        import os

        from .paper_scalp_store import ingest_paper_scalp

        secret = os.environ.get("PAPER_SCALP_PUSH_SECRET", "").strip()
        if not secret:
            secret = os.environ.get("TRADER_SNAPSHOT_SECRET", "").strip()
        if secret:
            got = request.headers.get("X-Paper-Scalp-Secret", "")
            if got != secret:
                return jsonify({"ok": False, "error": "unauthorized"}), 401
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"ok": False, "error": "expected JSON object"}), 400
        ingest_paper_scalp(body)
        return jsonify({"ok": True})

    return app


def run(state):
    app = create_app(state)
    log.info("Dashboard on http://%s:%d", config.DASHBOARD_HOST, config.DASHBOARD_PORT)
    app.run(host=config.DASHBOARD_HOST, port=config.DASHBOARD_PORT,
            debug=config.DASHBOARD_DEBUG, use_reloader=False, threaded=True)
