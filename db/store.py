"""SQLite helpers — single source of truth for DB access."""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

import config

log = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).parent / "schema.sql"


def now_ms() -> int:
    return int(time.time() * 1000)


def _configure_connection(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")


def ensure_db_healthy() -> None:
    """Recreate DB if corrupted (common on ephemeral cloud disks under heavy I/O)."""
    db_path = config.DB_PATH
    if not db_path.exists():
        return
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        _configure_connection(conn)
        row = conn.execute("PRAGMA integrity_check").fetchone()
        conn.close()
        if row and str(row[0]).lower() == "ok":
            return
    except sqlite3.DatabaseError:
        pass

    ts = int(time.time())
    backup = db_path.with_suffix(f".corrupt-{ts}.db")
    log.warning("SQLite corrupt — moving %s → %s and recreating schema", db_path, backup)
    try:
        db_path.rename(backup)
    except OSError:
        db_path.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        p.unlink(missing_ok=True)


def init_db() -> None:
    """Create tables if they don't exist."""
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    ensure_db_healthy()
    with connect() as conn:
        with open(SCHEMA_PATH, "r") as f:
            conn.executescript(f.read())
        conn.commit()


@contextmanager
def connect():
    conn = sqlite3.connect(str(config.DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    _configure_connection(conn)
    try:
        yield conn
    finally:
        conn.close()


# ----- predictions ------------------------------------------------------

def insert_prediction(row: dict[str, Any]) -> int:
    sql = """
    INSERT OR REPLACE INTO predictions
        (candle_open_ms, predicted_at_ms, seconds_into, pred_dir, pred_proba,
         confidence, open_price, price_at_pred, model_version, features_json)
    VALUES (:candle_open_ms, :predicted_at_ms, :seconds_into, :pred_dir,
            :pred_proba, :confidence, :open_price, :price_at_pred,
            :model_version, :features_json)
    """
    with connect() as conn:
        cur = conn.execute(sql, row)
        conn.commit()
        return cur.lastrowid


def finalize_prediction(
    candle_open_ms: int,
    open_price: float,
    close_price: float,
    actual_dir: int,
    correct: int,
) -> None:
    """Persist canonical candle OHLC + outcome (open and close must match actual_dir)."""
    sql = """
    UPDATE predictions
       SET open_price = ?, close_price = ?, actual_dir = ?, correct = ?, closed_at_ms = ?
     WHERE candle_open_ms = ?
    """
    with connect() as conn:
        conn.execute(
            sql,
            (open_price, close_price, actual_dir, correct, now_ms(), candle_open_ms),
        )
        conn.commit()


def reconcile_finalized_outcomes(limit: int = 80) -> int:
    """Re-fetch Binance 5m OHLC and fix rows where actual_dir disagrees with prices."""
    from live.rest_quote import fetch_5m_kline

    import config

    fixed = 0
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT candle_open_ms, pred_dir, open_price, close_price, actual_dir
              FROM predictions
             WHERE close_price IS NOT NULL
             ORDER BY candle_open_ms DESC
             LIMIT ?
            """,
            (limit,),
        ).fetchall()
        for r in rows:
            cm = int(r["candle_open_ms"])
            ohlc = fetch_5m_kline(cm, config.SYMBOL)
            if not ohlc:
                continue
            o = float(ohlc["open"])
            c = float(ohlc["close"])
            actual = 1 if c > o else 0
            stored_actual = r["actual_dir"]
            stored_open = float(r["open_price"] or 0)
            stored_close = float(r["close_price"] or 0)
            pred_dir = int(r["pred_dir"])
            needs_fix = (
                stored_actual is None
                or int(stored_actual) != actual
                or abs(stored_open - o) > 0.02
                or abs(stored_close - c) > 0.02
            )
            if not needs_fix:
                continue
            correct = int(pred_dir == actual)
            conn.execute(
                """
                UPDATE predictions
                   SET open_price = ?, close_price = ?, actual_dir = ?, correct = ?
                 WHERE candle_open_ms = ?
                """,
                (o, c, actual, correct, cm),
            )
            fixed += 1
        if fixed:
            conn.commit()
    if fixed:
        log.info("Reconciled %d prediction outcome(s) from Binance 5m klines", fixed)
    return fixed


def recent_predictions(limit: int = 50) -> list[dict]:
    sql = """
    SELECT * FROM predictions
     ORDER BY candle_open_ms DESC
     LIMIT ?
    """
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, (limit,))]


def performance_summary() -> dict:
    """Compute rolling accuracy windows on the fly."""
    out = {}
    with connect() as conn:
        for label, n in [("last_50", 50), ("last_200", 200), ("last_1000", 1000)]:
            row = conn.execute("""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN correct=1 THEN 1 ELSE 0 END) AS correct
                  FROM (SELECT correct FROM predictions
                         WHERE correct IS NOT NULL
                         ORDER BY candle_open_ms DESC LIMIT ?)
            """, (n,)).fetchone()
            total = row["total"] or 0
            correct = row["correct"] or 0
            out[label] = {
                "total": total,
                "correct": correct,
                "accuracy": (correct / total) if total else 0.0,
            }
    return out


# ----- live seconds -----------------------------------------------------

def insert_live_second(row: dict[str, Any]) -> None:
    sql = """
    INSERT OR REPLACE INTO live_seconds
        (candle_open_ms, sec_open_ms, open, high, low, close, volume, trades)
    VALUES (:candle_open_ms, :sec_open_ms, :open, :high, :low, :close,
            :volume, :trades)
    """
    with connect() as conn:
        conn.execute(sql, row)
        conn.commit()


def get_live_seconds(candle_open_ms: int) -> list[dict]:
    sql = """
    SELECT * FROM live_seconds
     WHERE candle_open_ms = ?
     ORDER BY sec_open_ms ASC
    """
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, (candle_open_ms,))]


def purge_old_seconds(keep_after_ms: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM live_seconds WHERE candle_open_ms < ?",
                     (keep_after_ms,))
        conn.commit()


# ----- orderbook --------------------------------------------------------

def insert_orderbook(row: dict[str, Any]) -> None:
    sql = """
    INSERT OR REPLACE INTO orderbook
        (ts_ms, candle_open_ms, bid_price, ask_price, spread,
         bid_vol_top5, ask_vol_top5, bid_vol_top20, ask_vol_top20,
         imbalance_top5, imbalance_top20, raw_json)
    VALUES (:ts_ms, :candle_open_ms, :bid_price, :ask_price, :spread,
            :bid_vol_top5, :ask_vol_top5, :bid_vol_top20, :ask_vol_top20,
            :imbalance_top5, :imbalance_top20, :raw_json)
    """
    with connect() as conn:
        conn.execute(sql, row)
        conn.commit()


def latest_orderbook() -> dict | None:
    with connect() as conn:
        r = conn.execute(
            "SELECT * FROM orderbook ORDER BY ts_ms DESC LIMIT 1"
        ).fetchone()
        return dict(r) if r else None


def orderbook_features_for_candle(candle_open_ms: int) -> dict:
    """Aggregate orderbook snapshots within a candle into features."""
    with connect() as conn:
        rows = conn.execute("""
            SELECT * FROM orderbook
             WHERE candle_open_ms = ?
             ORDER BY ts_ms ASC
        """, (candle_open_ms,)).fetchall()
    if not rows:
        return {}
    imb5 = [r["imbalance_top5"] for r in rows]
    imb20 = [r["imbalance_top20"] for r in rows]
    spreads = [r["spread"] for r in rows]
    return {
        "ob_imb5_mean": _mean(imb5),
        "ob_imb5_last": imb5[-1],
        "ob_imb5_trend": (imb5[-1] - imb5[0]) if len(imb5) > 1 else 0.0,
        "ob_imb20_mean": _mean(imb20),
        "ob_imb20_last": imb20[-1],
        "ob_spread_mean": _mean(spreads),
        "ob_spread_last": spreads[-1],
        "ob_samples": len(rows),
    }


def _mean(xs: Iterable[float]) -> float:
    xs = list(xs)
    return sum(xs) / len(xs) if xs else 0.0


# ----- failures ---------------------------------------------------------

def insert_failure(prediction_id: int, candle_open_ms: int,
                   notes: str, feature_diffs: dict) -> None:
    sql = """
    INSERT INTO failures
        (prediction_id, candle_open_ms, notes, feature_diffs, created_at_ms)
    VALUES (?, ?, ?, ?, ?)
    """
    with connect() as conn:
        conn.execute(sql, (prediction_id, candle_open_ms, notes,
                           json.dumps(feature_diffs), now_ms()))
        conn.commit()


def recent_failures(limit: int = 20) -> list[dict]:
    with connect() as conn:
        return [dict(r) for r in conn.execute("""
            SELECT f.*, p.pred_proba, p.pred_dir, p.actual_dir, p.open_price, p.close_price
              FROM failures f
              JOIN predictions p ON p.id = f.prediction_id
             ORDER BY f.created_at_ms DESC
             LIMIT ?
        """, (limit,))]


def last_finalized_predictions(limit: int = 2) -> list[dict]:
    """Most recent closed predictions (newest first), with features for delta views."""
    with connect() as conn:
        rows = conn.execute("""
            SELECT * FROM predictions
             WHERE correct IS NOT NULL
               AND features_json IS NOT NULL
               AND TRIM(features_json) != ''
             ORDER BY candle_open_ms DESC
             LIMIT ?
        """, (limit,)).fetchall()
    return [dict(r) for r in rows]
