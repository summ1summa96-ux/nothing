"""Shared CSV row formatting for hosted prediction exports."""
from __future__ import annotations


def confidence_fields(pred_proba: float, confidence: float) -> dict:
    """Human-readable confidence columns (percent scale 0–100)."""
    proba = float(pred_proba)
    conf = float(confidence)
    conf_pct = round(conf * 100.0, 2)
    up_pct = round(proba * 100.0, 2)
    down_pct = round((1.0 - proba) * 100.0, 2)
    return {
        "pred_up_percent": up_pct,
        "pred_down_percent": down_pct,
        "confidence_percent": conf_pct,
        "confidence_display": f"{conf_pct:.2f}%",
        "confidence_tier": _confidence_tier(conf_pct),
        "trader_min_confidence_percent": 90.0,
        "meets_trader_90pct": "YES" if conf_pct >= 90.0 else "NO",
    }


def _confidence_tier(conf_pct: float) -> str:
    if conf_pct >= 90.0:
        return "HIGH_90+"
    if conf_pct >= 70.0:
        return "MEDIUM_70_89"
    if conf_pct >= 50.0:
        return "LOW_50_69"
    return "VERY_LOW_<50"
