"""Scheduled full retrain (default hourly on Fly): wipe raw klines → download fresh window → build_dataset → train → train_on_patterns.

Reads defaults from ``config`` (``RETRAIN_HISTORY_DAYS``, ``AUTO_RETRAIN_INTERVAL_S``, etc.).

Usage:
    # Loop forever (default interval from config.AUTO_RETRAIN_INTERVAL_S, typically 1 hour)
    python -m scripts.auto_retrain_scheduler

    # Single run (no loop), useful for cron or manual smoke tests
    python -m scripts.auto_retrain_scheduler --once

    # Custom interval (seconds)
    python -m scripts.auto_retrain_scheduler --interval 7200

Overlap protection: advisory lock file ``storage/logs/auto_retrain.lock`` (skip cycle if another run holds it).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config
from data.downloader import download_range

LOG = logging.getLogger(__name__)

LOCK_PATH = config.STORAGE / "logs" / "auto_retrain.lock"
SESSION_STATE_PATH = config.STORAGE / "logs" / "auto_retrain_session_state.json"


def parse_utc_slots(raw: str) -> list[tuple[int, int]]:
    """Parse ``07:00,13:00`` → sorted unique (hour, minute) in UTC."""
    slots: list[tuple[int, int]] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            raise ValueError(f"Invalid UTC slot {part!r} (expected HH:MM)")
        h_s, m_s = part.split(":", 1)
        h, m = int(h_s), int(m_s)
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError(f"Invalid UTC slot {part!r}")
        slots.append((h, m))
    if not slots:
        raise ValueError("RETRAIN_UTC_SLOTS is empty")
    return sorted(set(slots))


def _slot_label(hour: int, minute: int) -> str:
    return f"{hour:02d}:{minute:02d}"


def _load_session_state(path: Path = SESSION_STATE_PATH) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except (OSError, json.JSONDecodeError) as e:
        LOG.warning("Could not read session state %s: %s", path, e)
    return {}


def _save_session_state(state: dict[str, str], path: Path = SESSION_STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def clear_raw_klines() -> int:
    """Remove cached Binance 1s CSV/ZIP under ``config.RAW_DIR``. Returns files deleted."""
    raw = config.RAW_DIR
    raw.mkdir(parents=True, exist_ok=True)
    pattern = f"{config.SYMBOL}-1s-*"
    n = 0
    for p in list(raw.glob(pattern + ".csv")) + list(raw.glob(pattern + ".zip")):
        try:
            p.unlink()
            n += 1
        except OSError as e:
            LOG.warning("Could not delete %s: %s", p, e)
    return n


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def acquire_run_lock(path: Path = LOCK_PATH) -> object | None:
    """Exclusive lock; returns handle with ``.release()`` or None if busy."""
    path.parent.mkdir(parents=True, exist_ok=True)

    class _Lock:
        def __init__(self) -> None:
            self._fd: int | None = None

        def release(self) -> None:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
            path.unlink(missing_ok=True)

    # Retry once after clearing stale lock
    for _attempt in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.write(fd, f"{os.getpid()}\n".encode())
            lock = _Lock()
            lock._fd = fd
            return lock
        except FileExistsError:
            try:
                stale_pid_s = path.read_text().strip().split()[0]
                stale_pid = int(stale_pid_s)
            except (OSError, ValueError, IndexError):
                stale_pid = -1
            if not _pid_alive(stale_pid):
                LOG.warning("Removing stale auto-retrain lock (pid %s)", stale_pid_s)
                path.unlink(missing_ok=True)
                continue
            LOG.info("Another auto-retrain holds %s (pid %s); skipping this cycle.", path, stale_pid_s)
            return None
    return None


def run_subprocess(module: str, extra_args: list[str]) -> None:
    cmd = [sys.executable, "-m", module, *extra_args]
    LOG.info("Exec: %s", " ".join(cmd))
    subprocess.run(cmd, cwd=str(config.ROOT), check=True)


def run_pipeline_once(
    *,
    days: int,
    workers: int,
    max_candles: int,
    pattern_top_k: int,
    skip_pattern: bool,
    allow_download_failures: bool,
    force_download: bool,
) -> bool:
    LOG.info("=== Auto-retrain cycle start ===")

    LOG.info("Clearing raw klines under %s …", config.RAW_DIR)
    removed = clear_raw_klines()
    LOG.info("Removed %d raw file(s)", removed)

    LOG.info(
        "Downloading %d days from Binance archive (force=%s) …",
        days, force_download,
    )
    res = download_range(days, max_workers=workers, force=force_download)
    LOG.info(
        "Download: ok=%d cached=%d failed=%d",
        len(res["ok"]),
        len(res["cached"]),
        len(res["fail"]),
    )
    if res["fail"]:
        for d, msg in res["fail"][:20]:
            LOG.warning("  %s: %s", d.date(), msg)
        if len(res["fail"]) > 20:
            LOG.warning("  … %d more failures", len(res["fail"]) - 20)
        if not allow_download_failures:
            LOG.error("Aborting cycle (download failures). Use --allow-download-failures to proceed anyway.")
            return False

    mc = max(1, int(max_candles))
    run_subprocess(
        "scripts.build_dataset",
        ["--max-candles", str(mc)],
    )
    run_subprocess("scripts.train", [])

    if skip_pattern:
        LOG.info("Skipping train_on_patterns (--skip-pattern)")
    else:
        try:
            run_subprocess(
                "scripts.train_on_patterns",
                ["--top-k", str(int(pattern_top_k))],
            )
        except subprocess.CalledProcessError as e:
            LOG.warning(
                "train_on_patterns exited %s — full model from scripts.train is still saved.",
                e.returncode,
            )

    LOG.info("=== Auto-retrain cycle finished OK ===")
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--interval",
        type=float,
        default=float(config.AUTO_RETRAIN_INTERVAL_S),  # env AUTO_RETRAIN_INTERVAL_S
        help=f"Seconds between cycles (default: config.AUTO_RETRAIN_INTERVAL_S = {config.AUTO_RETRAIN_INTERVAL_S})",
    )
    ap.add_argument("--once", action="store_true", help="Run one cycle then exit")
    ap.add_argument("--days", type=int, default=config.RETRAIN_HISTORY_DAYS, help="Days of 1s history to fetch")
    ap.add_argument(
        "--workers",
        type=int,
        default=config.RETRAIN_DOWNLOAD_WORKERS,
        help="Parallel download workers",
    )
    ap.add_argument(
        "--max-candles",
        type=int,
        default=config.RETRAIN_MAX_CANDLES,
        help="Passed to build_dataset --max-candles",
    )
    ap.add_argument("--pattern-top-k", type=int, default=config.RETRAIN_PATTERN_TOP_K)
    ap.add_argument("--skip-pattern", action="store_true",
                    help="Skip train_on_patterns (default: config.RETRAIN_SKIP_PATTERN)")
    ap.add_argument("--no-force-download", action="store_true",
                    help="Reuse cached daily ZIPs when present (faster hourly runs)")
    ap.add_argument(
        "--allow-download-failures",
        action="store_true",
        help="Continue even if some daily downloads failed (not recommended)",
    )
    ap.add_argument(
        "--purge-raw-dir",
        action="store_true",
        help=f"Remove entire contents of {config.RAW_DIR} before download (default only deletes *-1s-* csv/zip)",
    )
    ap.add_argument(
        "--initial-delay",
        type=float,
        default=float(config.AUTO_RETRAIN_INITIAL_DELAY_S),
        help="Seconds to wait before the first cycle (default: config.AUTO_RETRAIN_INITIAL_DELAY_S)",
    )
    ap.add_argument(
        "--session-schedule",
        action="store_true",
        help="Run full retrain once per UTC day at each slot in RETRAIN_UTC_SLOTS (default Fly: 07,13,16,22)",
    )
    ap.add_argument(
        "--utc-slots",
        type=str,
        default=config.RETRAIN_UTC_SLOTS,
        help="Comma-separated HH:MM UTC triggers (default: config.RETRAIN_UTC_SLOTS)",
    )
    args = ap.parse_args()
    skip_pattern = args.skip_pattern or config.RETRAIN_SKIP_PATTERN
    force_download = config.RETRAIN_FORCE_DOWNLOAD and not args.no_force_download

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    def cycle() -> None:
        lock = acquire_run_lock()
        if lock is None:
            return
        try:
            if args.purge_raw_dir:
                LOG.warning("Purging entire raw dir: %s", config.RAW_DIR)
                config.RAW_DIR.mkdir(parents=True, exist_ok=True)
                for child in config.RAW_DIR.iterdir():
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        try:
                            child.unlink()
                        except OSError as e:
                            LOG.warning("Could not delete %s: %s", child, e)
            run_pipeline_once(
                days=args.days,
                workers=args.workers,
                max_candles=args.max_candles,
                pattern_top_k=args.pattern_top_k,
                skip_pattern=skip_pattern,
                allow_download_failures=args.allow_download_failures,
                force_download=force_download,
            )
        except subprocess.CalledProcessError as e:
            LOG.exception("Pipeline failed (exit %s)", e.returncode)
        except Exception:
            LOG.exception("Pipeline crashed")
        finally:
            lock.release()

    if args.once:
        cycle()
        return

    use_session = args.session_schedule or config.AUTO_RETRAIN_MODE == "session"
    if use_session:
        try:
            slots = parse_utc_slots(args.utc_slots)
        except ValueError as e:
            LOG.error("%s", e)
            sys.exit(1)
        grace = max(1, int(config.RETRAIN_SESSION_GRACE_MINUTES))
        poll_s = max(15.0, float(config.RETRAIN_SCHEDULER_POLL_S))
        initial_delay = max(0.0, float(args.initial_delay))
        if initial_delay > 0:
            LOG.info("Waiting %.0fs before session scheduler starts …", initial_delay)
            time.sleep(initial_delay)
        labels = ", ".join(_slot_label(h, m) for h, m in slots)
        LOG.info(
            "Session auto-retrain: UTC slots [%s], grace=%d min, poll=%.0fs — same pipeline as train_full_parity.sh",
            labels,
            grace,
            poll_s,
        )
        state = _load_session_state()
        while True:
            now = datetime.now(timezone.utc)
            today = now.date().isoformat()
            for hour, minute in slots:
                key = _slot_label(hour, minute)
                slot_start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                slot_end = slot_start + timedelta(minutes=grace)
                if slot_start <= now < slot_end and state.get(key) != today:
                    LOG.info("UTC session slot %s — starting retrain (date %s)", key, today)
                    cycle()
                    state[key] = today
                    _save_session_state(state)
            time.sleep(poll_s)
        return

    initial_delay = max(0.0, float(args.initial_delay))
    if initial_delay > 0:
        LOG.info("Waiting %.0fs before first retrain (dashboard stays responsive) …", initial_delay)
        time.sleep(initial_delay)

    interval = max(60.0, float(args.interval))
    LOG.info(
        "Auto-retrain daemon: interval=%ss (~%.2fh), days=%d — Ctrl+C to stop",
        interval,
        interval / 3600.0,
        args.days,
    )
    while True:
        t0 = time.monotonic()
        cycle()
        elapsed = time.monotonic() - t0
        sleep_s = max(0.0, interval - elapsed)
        if sleep_s > 0:
            LOG.info("Sleeping %.0fs until next cycle …", sleep_s)
            time.sleep(sleep_s)


if __name__ == "__main__":
    main()
