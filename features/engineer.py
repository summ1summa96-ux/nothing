"""Cross-candle feature engineering.

Adds wide context to each row from previous candles, all strictly using
data available BEFORE the prediction moment (second 90 of the current
candle).

  - Sequence features: last N candle colors + run/alternation patterns
  - Lag features at depths 1..12 for body/range/volume/wicks/etc.
  - Rolling-window features: mean/std/min/max over many windows
  - Trend features at multiple horizons
  - Interaction features (vol×range, body×volume, etc.)
  - Calendar features: hour-of-day, minute-of-hour, day-of-week, session,
    weekend flag, distance to/from session opens, sin/cos cyclic encoding
"""
from __future__ import annotations

import numpy as np
import pandas as pd

import config


# =====================================================================
# Target
# =====================================================================

def add_target(df: pd.DataFrame) -> pd.DataFrame:
    """Target = 1 if the candle's eventual close > its open, else 0.

    We're predicting *this* candle's close direction from features
    measurable at second 90.
    """
    df = df.copy()
    df[config.TARGET] = (df["close"] > df["open"]).astype(int)
    return df


# =====================================================================
# Sequence features
# =====================================================================

def add_sequence_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    color = df["color"].to_numpy()

    # Last N candle colors (binary)
    for k in range(1, config.SEQ_LOOKBACK + 1):
        df[f"prev_color_{k}"] = pd.Series(color).shift(k).fillna(0).astype(int)

    # Run length of consecutive same-colored candles ending at the PREVIOUS one
    run_lens = []
    last = -1
    cur = 0
    for i, c in enumerate(color):
        if i == 0:
            run_lens.append(0)
            last = c
            cur = 1
            continue
        run_lens.append(cur)
        if c == last:
            cur += 1
        else:
            cur = 1
            last = c
    df["prev_run_length"] = run_lens

    df["prev_run_green"] = ((df["prev_color_1"] == 1) & (df["prev_run_length"] >= 1)).astype(int)
    df["prev_run_red"] = ((df["prev_color_1"] == 0) & (df["prev_run_length"] >= 1)).astype(int)

    # Long streaks (user's "3-same → 4th reverses" intuition)
    df["streak3_same"] = (
        (df["prev_color_1"] == df["prev_color_2"]) &
        (df["prev_color_2"] == df["prev_color_3"])
    ).astype(int)
    df["streak4_same"] = (
        df["streak3_same"] & (df["prev_color_3"] == df["prev_color_4"])
    ).astype(int)
    df["streak5_same"] = (
        df["streak4_same"] & (df["prev_color_4"] == df["prev_color_5"])
    ).astype(int)

    # Alternation patterns
    df["last3_alternating"] = (
        (df["prev_color_1"] != df["prev_color_2"]) &
        (df["prev_color_2"] != df["prev_color_3"])
    ).astype(int)
    df["last5_alternating"] = (
        df["last3_alternating"] &
        (df["prev_color_3"] != df["prev_color_4"]) &
        (df["prev_color_4"] != df["prev_color_5"])
    ).astype(int)

    # Fraction of greens in last N (longer memory)
    for k in (3, 5, 8, 12):
        cols = [f"prev_color_{i}" for i in range(1, k + 1)]
        df[f"green_frac_last{k}"] = df[cols].sum(axis=1) / k

    # Pack last 8 colors as a single integer (bitmask) — gives the model
    # the ability to learn arbitrary 8-candle pattern lookups
    bitmask = pd.Series(0, index=df.index)
    for i in range(1, 9):
        bitmask = bitmask + df[f"prev_color_{i}"] * (2 ** (i - 1))
    df["color_pattern_last8"] = bitmask.astype(int)

    return df


# =====================================================================
# Lag features
# =====================================================================

# Columns to lag (these describe the previous candle's behavior)
LAG_COLS = [
    "body_pct", "body_abs_pct", "range_pct", "volume", "quote_volume", "trades",
    "upper_wick_pct", "lower_wick_pct",
    "max_up_excursion", "max_down_excursion", "mfe_mae_ratio",
    "excursion_asymmetry",
    "taker_buy_ratio", "path_efficiency", "realized_vol_1s", "max_1s_move",
    "n_jumps_2sigma", "n_jumps_3sigma", "jump_ratio", "bipower_var",
    "high_position_pct", "low_position_pct",
    "first_reversal_sec", "had_reversal", "n_crossings_of_open",
    "vol_early_late_ratio", "tb_early_late_ratio",
    "n_strong_buy_secs", "n_strong_sell_secs",
    "mean_tb_share_per_sec", "std_tb_share_per_sec",
    "all_ret", "all_std_ret", "all_skew_ret", "all_kurt_ret",
    "all_ac1", "all_hurst",
]


def add_lag_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    available_cols = [c for c in LAG_COLS if c in df.columns]
    for c in available_cols:
        for lag in config.LAG_DEPTHS:
            df[f"{c}_lag{lag}"] = df[c].shift(lag)
    return df


# =====================================================================
# Rolling-window regime features
# =====================================================================

ROLLING_BASE_COLS = [
    "realized_vol_1s", "range_pct", "volume", "body_abs_pct",
    "taker_buy_ratio", "max_up_excursion", "max_down_excursion",
    "n_jumps_2sigma", "all_ac1",
]


def add_regime_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    available = [c for c in ROLLING_BASE_COLS if c in df.columns]
    for c in available:
        shifted = df[c].shift(1)
        for w in config.ROLLING_WINDOWS:
            df[f"{c}_roll{w}_mean"] = shifted.rolling(w, min_periods=max(3, w // 4)).mean()
            df[f"{c}_roll{w}_std"] = shifted.rolling(w, min_periods=max(3, w // 4)).std()
        # Ratio of short-window vol to long-window vol = regime shift
        if c == "realized_vol_1s":
            df["vol_regime_12_72"] = (
                df["realized_vol_1s_roll12_mean"] /
                (df["realized_vol_1s_roll72_mean"] + 1e-9)
            )
            df["vol_regime_24_288"] = (
                df["realized_vol_1s_roll24_mean"] /
                (df["realized_vol_1s_roll288_mean"] + 1e-9)
            )

    # Trend at multiple horizons
    df["close_shift1"] = df["close"].shift(1)
    for h in (3, 6, 12, 24, 48, 72, 144, 288):
        df[f"trend_{h}"] = (
            df["close_shift1"] - df["close"].shift(h + 1)
        ) / (df["close"].shift(h + 1) + 1e-9)
    df = df.drop(columns=["close_shift1"])

    # Distance from recent extreme high/low
    for w in (24, 72, 144, 288):
        df[f"dist_from_high_{w}"] = (
            df["high"].shift(1).rolling(w, min_periods=max(3, w // 4)).max()
            - df["close"].shift(1)
        ) / (df["close"].shift(1) + 1e-9)
        df[f"dist_from_low_{w}"] = (
            df["close"].shift(1)
            - df["low"].shift(1).rolling(w, min_periods=max(3, w // 4)).min()
        ) / (df["close"].shift(1) + 1e-9)

    return df


# =====================================================================
# Interaction features
# =====================================================================

def add_interaction_features(df: pd.DataFrame) -> pd.DataFrame:
    """Multiplicative interactions between f90_ features that the model
    might otherwise need many splits to learn."""
    df = df.copy()
    # Only add if base columns exist
    if "f90_w0_90_ret" in df.columns and "f90_w0_90_vol_sum" in df.columns:
        df["f90_ret_x_vol"] = df["f90_w0_90_ret"] * np.log1p(df["f90_w0_90_vol_sum"])
    if "f90_w0_30_ret" in df.columns and "f90_w60_90_ret" in df.columns:
        df["f90_early_late_ret_align"] = (
            np.sign(df["f90_w0_30_ret"]) * np.sign(df["f90_w60_90_ret"])
        )
        df["f90_ret_acceleration"] = df["f90_w60_90_ret"] - df["f90_w0_30_ret"]
    if "f90_all_tb_share" in df.columns and "f90_w0_90_ret" in df.columns:
        df["f90_tb_ret_align"] = (
            (df["f90_all_tb_share"] - 0.5) * np.sign(df["f90_w0_90_ret"])
        )
    return df


# =====================================================================
# Calendar / time-of-day
# =====================================================================

def add_time_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    ts = pd.to_datetime(df["candle_open_ms"], unit="ms", utc=True)
    df["hour_utc"] = ts.dt.hour.astype(int)
    df["minute_of_hour"] = ts.dt.minute.astype(int)
    df["minute_of_day"] = (ts.dt.hour * 60 + ts.dt.minute).astype(int)
    df["dow"] = ts.dt.dayofweek.astype(int)
    df["day_of_month"] = ts.dt.day.astype(int)
    df["hour_of_week"] = (ts.dt.dayofweek * 24 + ts.dt.hour).astype(int)
    df["is_weekend"] = (ts.dt.dayofweek >= 5).astype(int)
    df["is_month_start"] = (ts.dt.day <= 3).astype(int)
    df["is_month_end"] = (ts.dt.day >= 28).astype(int)
    # Quarter-of-year as a discrete feature
    df["month"] = ts.dt.month.astype(int)
    df["quarter"] = ts.dt.quarter.astype(int)

    # Cyclic encodings
    df["sin_hour"] = np.sin(2 * np.pi * df["hour_utc"] / 24)
    df["cos_hour"] = np.cos(2 * np.pi * df["hour_utc"] / 24)
    df["sin_minute"] = np.sin(2 * np.pi * df["minute_of_day"] / 1440)
    df["cos_minute"] = np.cos(2 * np.pi * df["minute_of_day"] / 1440)
    df["sin_dow"] = np.sin(2 * np.pi * df["dow"] / 7)
    df["cos_dow"] = np.cos(2 * np.pi * df["dow"] / 7)
    df["sin_hour_of_week"] = np.sin(2 * np.pi * df["hour_of_week"] / 168)
    df["cos_hour_of_week"] = np.cos(2 * np.pi * df["hour_of_week"] / 168)

    # Session flags (UTC)
    df["asia_session"] = ((df["hour_utc"] >= 0) & (df["hour_utc"] < 8)).astype(int)
    df["europe_session"] = ((df["hour_utc"] >= 7) & (df["hour_utc"] < 16)).astype(int)
    df["us_session"] = ((df["hour_utc"] >= 13) & (df["hour_utc"] < 22)).astype(int)
    df["ist_pm_zone"] = ((df["hour_utc"] >= 9) & (df["hour_utc"] < 11)).astype(int)

    # Distance to/from session opens in minutes
    asia_open_min = 0
    europe_open_min = 7 * 60
    us_open_min = 13 * 60 + 30
    df["mins_since_asia_open"] = (df["minute_of_day"] - asia_open_min) % 1440
    df["mins_since_europe_open"] = (df["minute_of_day"] - europe_open_min) % 1440
    df["mins_since_us_open"] = (df["minute_of_day"] - us_open_min) % 1440

    # Top-of-hour and quarter-hour flags (round numbers attract behavior)
    df["is_top_of_hour"] = (df["minute_of_hour"] == 0).astype(int)
    df["is_quarter_hour"] = (df["minute_of_hour"] % 15 == 0).astype(int)
    df["is_half_hour"] = (df["minute_of_hour"] == 30).astype(int)

    return df


# =====================================================================
# Final assembly — what's safe to feed the model
# =====================================================================

# Columns describing the FULL candle (not safe — would leak the target).
# Every feature derived from the full candle's path beyond second 90 is
# excluded from the model input.
_FULL_CANDLE_LEAKY_PREFIXES = ("all_", "w0_300_", "w60_120_", "w120_180_",
                                "w180_240_", "w240_300_", "w0_150_", "w150_300_")

_FULL_CANDLE_LEAKY_NAMES = {
    "open", "high", "low", "close", "volume", "quote_volume", "trades",
    "color", "body_pct", "body_abs_pct", "body_to_open_pct",
    "upper_wick_pct", "lower_wick_pct", "range_pct",
    "high_second", "low_second", "high_first",
    "high_position_pct", "low_position_pct",
    "first_reversal_sec", "had_reversal", "n_crossings_of_open",
    "max_up_excursion", "max_down_excursion", "mfe_mae_ratio",
    "excursion_asymmetry",
    "vol_peak_second", "vol_peak_pct_total", "vol_peak_position_pct",
    "taker_buy_ratio",
    "path_efficiency", "abs_path_pct",
    "realized_vol_1s", "max_1s_move", "n_jumps_2sigma", "n_jumps_3sigma",
    "bipower_var", "jump_ratio",
    "vol_early_late_ratio", "tb_early_late_ratio",
    "n_strong_buy_secs", "n_strong_sell_secs",
    "mean_tb_share_per_sec", "std_tb_share_per_sec",
    "n_seconds",
    "candle_open_ms", "dt_utc",
    config.TARGET,
}


def _is_leaky(col: str) -> bool:
    if col in _FULL_CANDLE_LEAKY_NAMES:
        return True
    for p in _FULL_CANDLE_LEAKY_PREFIXES:
        if col.startswith(p):
            return True
    return False


def build_features(df: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    df = add_target(df)
    df = add_sequence_features(df).copy()        # defragment
    df = add_lag_features(df).copy()             # defragment
    df = add_regime_features(df).copy()          # defragment
    df = add_interaction_features(df).copy()     # defragment
    df = add_time_features(df).copy()            # defragment

    feature_cols = [c for c in df.columns if not _is_leaky(c)]

    # Drop early rows that are NaN due to lookbacks
    df_clean = df.dropna(subset=feature_cols).reset_index(drop=True)
    return df_clean, feature_cols


if __name__ == "__main__":
    from data.aggregator import aggregate_all
    raw = aggregate_all()
    df, feats = build_features(raw)
    print("shape:", df.shape, "  #features:", len(feats))
    print("first 30 features:", feats[:30])
