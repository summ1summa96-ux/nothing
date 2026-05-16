"""1-second → 5-minute aggregation with a wide intra-candle feature surface.

Design principle (per the user): we dump as many statistics about what happened
inside the candle's first 90 seconds as we can compute from the 1s tape, and
let the model decide which ones connect to UP/DOWN.

For every f90_* feature there's a matching computation the live predictor runs
at second 90 using its own 1s buffer. Train/serve parity is enforced by both
sides calling `_intra_features` on the same shape of dataframe.
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd
from tqdm import tqdm

import config
from data.downloader import KLINE_COLUMNS, list_local_csvs

log = logging.getLogger(__name__)

CANDLE_MS = config.CANDLE_SECONDS * 1000  # 300_000


# =====================================================================
# CSV loading
# =====================================================================

def _load_csv(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, header=None, names=KLINE_COLUMNS)
    for col in ("open", "high", "low", "close", "volume",
                "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
        df[col] = df[col].astype(np.float64)
    df["open_time"] = df["open_time"].astype(np.int64)
    df["close_time"] = df["close_time"].astype(np.int64)
    df["count"] = df["count"].astype(np.int64)
    if df["open_time"].iloc[0] > 10**14:  # microsecond timestamps
        df["open_time"] //= 1000
        df["close_time"] //= 1000
    return df


def _bucket_5m(open_time_ms: pd.Series) -> pd.Series:
    return (open_time_ms // CANDLE_MS) * CANDLE_MS


# =====================================================================
# Statistical helpers — no judgment, just dump numbers
# =====================================================================

def _safe(x, default=0.0):
    try:
        if x is None or np.isnan(x) or np.isinf(x):
            return default
    except (TypeError, ValueError):
        return default
    return float(x)


def _moments(arr: np.ndarray) -> dict:
    """Mean, std, skew, kurt, min, max, median, IQR, range."""
    if arr.size == 0:
        return dict(mean=0, std=0, skew=0, kurt=0, min=0, max=0,
                    median=0, iqr=0, range=0)
    m = float(np.mean(arr))
    sd = float(np.std(arr))
    if sd > 1e-12 and arr.size > 2:
        z = (arr - m) / sd
        skew = float(np.mean(z ** 3))
        kurt = float(np.mean(z ** 4) - 3.0)
    else:
        skew = 0.0
        kurt = 0.0
    q25, q50, q75 = np.percentile(arr, [25, 50, 75]) if arr.size >= 2 else (m, m, m)
    return dict(mean=m, std=sd, skew=skew, kurt=kurt,
                min=float(arr.min()), max=float(arr.max()),
                median=float(q50), iqr=float(q75 - q25),
                range=float(arr.max() - arr.min()))


def _entropy(probs: np.ndarray) -> float:
    p = probs[probs > 0]
    if p.size == 0:
        return 0.0
    return float(-(p * np.log(p)).sum())


def _autocorr(arr: np.ndarray, lag: int) -> float:
    if arr.size <= lag + 1:
        return 0.0
    a = arr[:-lag] - arr[:-lag].mean()
    b = arr[lag:] - arr[lag:].mean()
    denom = np.sqrt((a * a).sum() * (b * b).sum())
    if denom < 1e-12:
        return 0.0
    return float((a * b).sum() / denom)


def _hurst_proxy(closes: np.ndarray) -> float:
    """Quick R/S Hurst proxy. 0.5 = random walk, >0.5 trending, <0.5 mean-reverting."""
    if closes.size < 20:
        return 0.5
    try:
        lags = [2, 4, 8, 16]
        tau = []
        for lag in lags:
            if lag >= closes.size:
                continue
            diff = np.subtract(closes[lag:], closes[:-lag])
            tau.append(np.sqrt(np.std(diff) + 1e-12))
        if len(tau) < 2:
            return 0.5
        poly = np.polyfit(np.log(lags[: len(tau)]), np.log(tau), 1)
        return float(poly[0] * 2.0)
    except Exception:
        return 0.5


def _max_run(signs: np.ndarray, target: int) -> int:
    """Longest consecutive run of `target` in `signs`."""
    if signs.size == 0:
        return 0
    best = cur = 0
    for s in signs:
        if s == target:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return int(best)


# =====================================================================
# Per-window statistics
# =====================================================================

def _window_stats(closes: np.ndarray, vols: np.ndarray, tb_vols: np.ndarray,
                  trades: np.ndarray, highs: np.ndarray, lows: np.ndarray,
                  prefix: str) -> dict:
    """Dump a wide statistical fingerprint of a sub-window of 1s data.

    Computes:
      - returns moments (mean/std/skew/kurt of 1s log-returns)
      - net return, max up/down 1s move
      - up/down/zero tick counts and run lengths
      - volume stats (sum, peak, peak-fraction, entropy, vwap, twap)
      - taker-buy aggression share & moments
      - range/wick stats
      - path length, path efficiency
      - autocorrelations lag-1/2/3
      - Hurst proxy
    """
    out: dict = {}
    if closes.size < 2:
        # Empty / single-point windows just return zeros so feature dim matches
        for k in (
            "ret", "log_ret", "mean_ret", "std_ret", "skew_ret", "kurt_ret",
            "max_up_1s", "max_down_1s", "n_up", "n_down", "n_zero",
            "max_run_up", "max_run_down", "up_down_ratio",
            "vol_sum", "vol_peak", "vol_peak_frac", "vol_entropy",
            "tb_share", "tb_share_std", "qv_proxy_vwap_dev",
            "high_minus_open", "low_minus_open", "range", "range_pct",
            "path_len", "path_eff", "abs_path_pct",
            "ac1", "ac2", "ac3", "hurst",
            "trades_sum", "trades_mean", "trades_max",
            "twap_dev", "vol_weighted_ret",
        ):
            out[f"{prefix}_{k}"] = 0.0
        return out

    open_px = float(closes[0])
    last_px = float(closes[-1])
    out[f"{prefix}_ret"] = (last_px - open_px) / open_px
    out[f"{prefix}_log_ret"] = float(np.log(last_px / open_px))

    diffs = np.diff(closes)
    rets = diffs / closes[:-1]
    mom = _moments(rets)
    out[f"{prefix}_mean_ret"] = mom["mean"]
    out[f"{prefix}_std_ret"] = mom["std"]
    out[f"{prefix}_skew_ret"] = mom["skew"]
    out[f"{prefix}_kurt_ret"] = mom["kurt"]
    out[f"{prefix}_max_up_1s"] = mom["max"]
    out[f"{prefix}_max_down_1s"] = mom["min"]

    signs = np.sign(diffs).astype(int)
    out[f"{prefix}_n_up"] = int((signs > 0).sum())
    out[f"{prefix}_n_down"] = int((signs < 0).sum())
    out[f"{prefix}_n_zero"] = int((signs == 0).sum())
    out[f"{prefix}_max_run_up"] = _max_run(signs, 1)
    out[f"{prefix}_max_run_down"] = _max_run(signs, -1)
    out[f"{prefix}_up_down_ratio"] = (
        out[f"{prefix}_n_up"] / max(out[f"{prefix}_n_down"], 1)
    )

    # Volume
    v_sum = float(vols.sum())
    out[f"{prefix}_vol_sum"] = v_sum
    out[f"{prefix}_vol_peak"] = float(vols.max()) if vols.size else 0.0
    out[f"{prefix}_vol_peak_frac"] = (vols.max() / v_sum) if v_sum > 0 else 0.0
    if v_sum > 0 and vols.size > 1:
        probs = vols / v_sum
        out[f"{prefix}_vol_entropy"] = _entropy(probs)
    else:
        out[f"{prefix}_vol_entropy"] = 0.0

    # Taker-buy aggression
    if v_sum > 0:
        out[f"{prefix}_tb_share"] = float(tb_vols.sum() / v_sum)
    else:
        out[f"{prefix}_tb_share"] = 0.5
    if vols.size > 1:
        per_sec_share = np.where(vols > 0, tb_vols / np.maximum(vols, 1e-9), 0.5)
        out[f"{prefix}_tb_share_std"] = float(np.std(per_sec_share))
    else:
        out[f"{prefix}_tb_share_std"] = 0.0

    # VWAP / TWAP deviations
    if v_sum > 0:
        vwap = float((closes * vols).sum() / v_sum)
        out[f"{prefix}_qv_proxy_vwap_dev"] = (last_px - vwap) / vwap
    else:
        out[f"{prefix}_qv_proxy_vwap_dev"] = 0.0
    twap = float(closes.mean())
    out[f"{prefix}_twap_dev"] = (last_px - twap) / twap if twap > 0 else 0.0

    # Volume-weighted return
    if vols[:-1].sum() > 0:
        out[f"{prefix}_vol_weighted_ret"] = float(
            (rets * vols[:-1]).sum() / vols[:-1].sum()
        )
    else:
        out[f"{prefix}_vol_weighted_ret"] = 0.0

    # Range / wicks within window
    win_high = float(highs.max())
    win_low = float(lows.min())
    out[f"{prefix}_high_minus_open"] = (win_high - open_px) / open_px
    out[f"{prefix}_low_minus_open"] = (win_low - open_px) / open_px
    out[f"{prefix}_range"] = win_high - win_low
    out[f"{prefix}_range_pct"] = (win_high - win_low) / open_px if open_px > 0 else 0.0

    # Path stats
    path_len = float(np.abs(diffs).sum())
    net_move = abs(last_px - open_px)
    out[f"{prefix}_path_len"] = path_len
    out[f"{prefix}_path_eff"] = (net_move / path_len) if path_len > 0 else 0.0
    out[f"{prefix}_abs_path_pct"] = path_len / open_px if open_px > 0 else 0.0

    # Autocorrelation of returns
    out[f"{prefix}_ac1"] = _autocorr(rets, 1)
    out[f"{prefix}_ac2"] = _autocorr(rets, 2)
    out[f"{prefix}_ac3"] = _autocorr(rets, 3)

    # Hurst proxy (only worth computing on longer windows)
    out[f"{prefix}_hurst"] = _hurst_proxy(closes) if closes.size >= 16 else 0.5

    # Trade counts
    out[f"{prefix}_trades_sum"] = float(trades.sum())
    out[f"{prefix}_trades_mean"] = float(trades.mean()) if trades.size else 0.0
    out[f"{prefix}_trades_max"] = float(trades.max()) if trades.size else 0.0

    return out


# =====================================================================
# Per-candle intra-candle feature extraction
# =====================================================================

def _intra_features(group: pd.DataFrame) -> dict:
    """Extract a wide feature dump from a window of 1s rows.

    Used twice per candle in training:
      - on the whole 5m group → produces base OHLCV + 'full candle' features
        that downstream we'll USE AS LAGS (never current-row leakage)
      - on the first 90s only → produces f90_* features (model input)

    Also used at live prediction time with the buffered first-90s rows.
    """
    n = len(group)
    if n == 0:
        return {}

    o = float(group["open"].iloc[0])
    h = float(group["high"].max())
    l = float(group["low"].min())
    c = float(group["close"].iloc[-1])
    v_total = float(group["volume"].sum())
    qv_total = float(group["quote_volume"].sum())
    trades_total = int(group["count"].sum())
    taker_buy_total = float(group["taker_buy_volume"].sum())

    base = {
        "open": o, "high": h, "low": l, "close": c,
        "volume": v_total, "quote_volume": qv_total,
        "trades": trades_total,
        "taker_buy_ratio": (taker_buy_total / v_total) if v_total > 0 else 0.5,
        "n_seconds": n,
    }

    body = c - o
    rng = max(h - l, 1e-9)
    base.update({
        "color": 1 if c > o else 0,
        "body_pct": body / rng,
        "body_abs_pct": abs(body) / rng,
        "upper_wick_pct": (h - max(o, c)) / rng,
        "lower_wick_pct": (min(o, c) - l) / rng,
        "range_pct": rng / o if o > 0 else 0,
        "body_to_open_pct": body / o if o > 0 else 0,
    })

    closes = group["close"].to_numpy(dtype=np.float64)
    highs = group["high"].to_numpy(dtype=np.float64)
    lows = group["low"].to_numpy(dtype=np.float64)
    vols = group["volume"].to_numpy(dtype=np.float64)
    tbvs = group["taker_buy_volume"].to_numpy(dtype=np.float64)
    trades = group["count"].to_numpy(dtype=np.float64)

    # ---- direction probes at many time points -------------------------
    for k in config.INTRA_SAMPLE_POINTS:
        idx = min(k - 1, n - 1)
        px_k = float(closes[idx])
        base[f"dir_at_{k}s"] = 1 if px_k > o else 0
        base[f"chg_at_{k}s"] = (px_k - o) / o if o > 0 else 0
        # Velocity proxy: chg per second
        base[f"vel_at_{k}s"] = (px_k - o) / o / max(idx + 1, 1) if o > 0 else 0

    # ---- second-by-second extrema timing ------------------------------
    high_idx = int(np.argmax(highs))
    low_idx = int(np.argmin(lows))
    base["high_second"] = high_idx
    base["low_second"] = low_idx
    base["high_first"] = 1 if high_idx < low_idx else 0
    base["high_position_pct"] = high_idx / max(n - 1, 1)
    base["low_position_pct"] = low_idx / max(n - 1, 1)

    # ---- first reversal -----------------------------------------------
    early_close = float(closes[min(4, n - 1)])
    early_dir = 1 if early_close > o else -1 if early_close < o else 0
    reversal_sec = -1
    if early_dir != 0:
        signs = np.sign(closes - o)
        mask = (signs != early_dir) & (signs != 0)
        if mask.any():
            reversal_sec = int(np.argmax(mask))
    base["first_reversal_sec"] = reversal_sec
    base["had_reversal"] = 1 if reversal_sec >= 0 else 0
    # How many times price crossed back through open
    sign_centered = np.sign(closes - o).astype(int)
    crossings = int(np.sum(np.abs(np.diff(sign_centered)) > 1))
    base["n_crossings_of_open"] = crossings

    # ---- excursions ---------------------------------------------------
    max_up = (h - o) / o if o > 0 else 0
    max_down = (o - l) / o if o > 0 else 0
    base["max_up_excursion"] = max_up
    base["max_down_excursion"] = max_down
    base["mfe_mae_ratio"] = max_up / (max_down + 1e-9)
    base["excursion_asymmetry"] = (max_up - max_down) / (max_up + max_down + 1e-9)

    # ---- volume distribution ------------------------------------------
    vol_peak_idx = int(np.argmax(vols)) if vols.size else 0
    base["vol_peak_second"] = vol_peak_idx
    base["vol_peak_pct_total"] = (vols[vol_peak_idx] / v_total) if v_total > 0 else 0
    base["vol_peak_position_pct"] = vol_peak_idx / max(n - 1, 1)

    # ---- per-window statistical fingerprints --------------------------
    # Each sub-window contributes ~30 features. The model decides what matters.
    for (a, b) in config.F90_SUBWINDOWS:
        if a >= n:
            continue
        bb = min(b, n)
        stats = _window_stats(
            closes[a:bb], vols[a:bb], tbvs[a:bb], trades[a:bb],
            highs[a:bb], lows[a:bb], prefix=f"w{a}_{b}",
        )
        base.update(stats)

    # ---- whole-candle stats (used as lag history in training) ---------
    whole = _window_stats(closes, vols, tbvs, trades, highs, lows, prefix="all")
    base.update(whole)

    # ---- 1s tape statistics on full candle ----------------------------
    diffs = np.diff(closes)
    base["realized_vol_1s"] = float(np.std(diffs)) if diffs.size else 0
    base["max_1s_move"] = float(np.max(np.abs(diffs))) if diffs.size else 0
    # Jump indicators
    if diffs.size >= 5:
        sd = np.std(diffs) + 1e-9
        base["n_jumps_2sigma"] = int(np.sum(np.abs(diffs) > 2 * sd))
        base["n_jumps_3sigma"] = int(np.sum(np.abs(diffs) > 3 * sd))
    else:
        base["n_jumps_2sigma"] = 0
        base["n_jumps_3sigma"] = 0
    # Bipower variation (jump-robust volatility)
    if diffs.size >= 2:
        adj = np.abs(diffs[:-1]) * np.abs(diffs[1:])
        base["bipower_var"] = float(adj.sum() * (np.pi / 2))
    else:
        base["bipower_var"] = 0.0
    # Jump ratio: realized var - bipower var
    rv = float((diffs ** 2).sum()) if diffs.size else 0
    base["jump_ratio"] = (rv - base["bipower_var"]) / (rv + 1e-9)

    # ---- path summary across the window -------------------------------
    path_len = float(np.abs(diffs).sum()) if diffs.size else 0
    net_move = abs(c - o)
    base["path_efficiency"] = (net_move / path_len) if path_len > 0 else 0
    base["abs_path_pct"] = path_len / o if o > 0 else 0

    # ---- early-vs-late aggression ratio -------------------------------
    half = max(n // 2, 1)
    early_vols = vols[:half].sum()
    late_vols = vols[half:].sum() if n > half else 0
    base["vol_early_late_ratio"] = early_vols / (late_vols + 1e-9)
    early_tb = tbvs[:half].sum()
    late_tb = tbvs[half:].sum() if n > half else 0
    base["tb_early_late_ratio"] = early_tb / (late_tb + 1e-9)

    # ---- count of strong-buy vs strong-sell seconds -------------------
    if vols.size > 0:
        sec_tb_share = np.where(vols > 0, tbvs / np.maximum(vols, 1e-9), 0.5)
        base["n_strong_buy_secs"] = int(np.sum(sec_tb_share > 0.7))
        base["n_strong_sell_secs"] = int(np.sum(sec_tb_share < 0.3))
        base["mean_tb_share_per_sec"] = float(np.mean(sec_tb_share))
        base["std_tb_share_per_sec"] = float(np.std(sec_tb_share))
    else:
        base["n_strong_buy_secs"] = 0
        base["n_strong_sell_secs"] = 0
        base["mean_tb_share_per_sec"] = 0.5
        base["std_tb_share_per_sec"] = 0.0

    return base


def _features_at_90s(group: pd.DataFrame) -> dict:
    """Same _intra_features but applied to the first 90s only.

    These f90_* columns are the model's actual input at prediction time.
    """
    g = group.iloc[: config.PREDICT_AT_SECOND].copy()
    feats = _intra_features(g)
    return {f"f90_{k}": v for k, v in feats.items()}


# =====================================================================
# Top-level aggregation
# =====================================================================

def aggregate_file(csv_path: Path) -> pd.DataFrame:
    """Aggregate one daily 1s CSV into 5m candles + intra-candle features."""
    df = _load_csv(csv_path)
    df["bucket"] = _bucket_5m(df["open_time"])

    rows_full = []
    rows_90 = []
    for bucket, grp in df.groupby("bucket", sort=True):
        grp = grp.sort_values("open_time").reset_index(drop=True)
        full = _intra_features(grp)
        full["candle_open_ms"] = int(bucket)
        f90 = _features_at_90s(grp)
        f90["candle_open_ms"] = int(bucket)
        rows_full.append(full)
        rows_90.append(f90)

    full_df = pd.DataFrame(rows_full)
    f90_df = pd.DataFrame(rows_90)
    merged = full_df.merge(f90_df, on="candle_open_ms")
    return merged


def aggregate_all(progress: bool = True, max_files: int | None = None) -> pd.DataFrame:
    csvs = list_local_csvs()
    if not csvs:
        raise RuntimeError("No CSVs in storage/raw/. Run download_history first.")
    if max_files is not None and max_files > 0:
        csvs = csvs[-int(max_files):]
        log.info("Aggregating last %d of %d daily CSV(s)", len(csvs), len(list_local_csvs()))

    frames = []
    it = tqdm(csvs, desc="Aggregating 1s→5m") if progress else csvs
    for p in it:
        try:
            frames.append(aggregate_file(p))
        except Exception as e:  # noqa: BLE001
            log.warning("Skipped %s: %s", p.name, e)

    df = pd.concat(frames, ignore_index=True)
    df = df.sort_values("candle_open_ms").reset_index(drop=True)
    df["dt_utc"] = pd.to_datetime(df["candle_open_ms"], unit="ms", utc=True)
    return df


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    df = aggregate_all()
    print("shape:", df.shape, "  columns:", len(df.columns))
    print(df.columns.tolist()[:40])
