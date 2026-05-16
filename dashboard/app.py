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
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from pathlib import Path

from flask import Flask, jsonify, render_template
from flask_cors import CORS

import config
import db
from live.rest_quote import fetch_spot_price

log = logging.getLogger(__name__)

_rest_price_cache: dict = {"price": None, "ts": 0.0}
_REST_PRICE_TTL_S = 3.0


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

    @app.route("/api/status")
    def api_status():
        lp = state["live_predictor"]
        ws = state["ws_client"]
        ob = state["orderbook_recorder"]
        out = lp.status() if lp else {}
        now_ms = int(time.time() * 1000)
        ob_live = ob.summary_for_api() if ob else None
        ob_age = None
        if ob_live and ob_live.get("ts_ms") is not None:
            try:
                ob_age = max(0, now_ms - int(ob_live["ts_ms"]))
            except (TypeError, ValueError):
                ob_age = None
        ws_ok = bool(ws and ws.healthy())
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
            "ws_healthy": ws_ok,
            "ws_connected": ws.connected if ws else False,
            "ws_last_msg_age_s": (
                int(time.time() - ws.last_msg_ts) if ws and ws.last_msg_ts else None
            ),
            "orderbook_latest": ob_live,
            "orderbook_ready": bool(ob_live),
            "orderbook_age_ms": ob_age,
            "latest_price_age_ms": price_age_ms,
            "latest_price_display": display_price,
            "latest_price_display_source": display_src,
        })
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

    return app


def run(state):
    app = create_app(state)
    log.info("Dashboard on http://%s:%d", config.DASHBOARD_HOST, config.DASHBOARD_PORT)
    app.run(host=config.DASHBOARD_HOST, port=config.DASHBOARD_PORT,
            debug=config.DASHBOARD_DEBUG, use_reloader=False, threaded=True)
