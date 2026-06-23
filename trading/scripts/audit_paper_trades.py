#!/usr/bin/env python3
"""Audit paper trades vs prediction outcome and filter rules."""
from __future__ import annotations

import json
import sys
import urllib.request

PRED = "https://btc-predictor-dharanidharan.fly.dev"
ENTRY_MAX = 0.76
STOP_MAX = 0.55
REENTRY_MIN = 0.65


def fetch_json(url: str, timeout: float = 12.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


def main() -> None:
  state_path = sys.argv[1] if len(sys.argv) > 1 else "/app/data/paper_live_state.json"
  with open(state_path) as f:
    s = json.load(f)
  trades = sorted(s.get("paper_trades", []), key=lambda t: t.get("timestamp", ""), reverse=True)

  by_candle: dict[int, list] = {}
  for t in trades:
    cm = int(t.get("candle_open_ms", 0))
    by_candle.setdefault(cm, []).append(t)

  correct_loss_legs = 0
  correct_win_legs = 0
  wrong_loss_legs = 0
  wrong_win_legs = 0
  rule_violations = 0
  correct_loss_candles = set()

  print("timestamp_utc side entry exit status pnl pred actual match rule_flags")
  for t in trades[:35]:
    cm = int(t.get("candle_open_ms", 0))
    side = t.get("side", "?")
    ep = float(t.get("entry_price") or 0)
    xp = float(t.get("exit_price") or 0)
    pnl = float(t.get("pnl_usdc") or 0)
    st = str(t.get("status", ""))
    ts = (t.get("timestamp") or "")[:19]
    pd = ad = None
    match = "?"
    try:
      pred = fetch_json(f"{PRED}/api/prediction/{cm}")
      ad = pred.get("actual_dir")
      pd = int(t.get("pred_dir", 1 if side == "UP" else 0))
      if ad is not None:
        match = "CORRECT" if pd == int(ad) else "WRONG"
    except Exception:
      match = "UNK"

    flags = []
    if ep > ENTRY_MAX + 1e-9:
      flags.append("entry>76")
      rule_violations += 1
    if st.upper().startswith("STOP") and ep <= STOP_MAX + 1e-9:
      flags.append("stop<=55")
    # Heuristic: if not first leg in candle and entry < reentry min, likely bad re-entry
    legs = by_candle.get(cm, [])
    idx = legs.index(t) if t in legs else -1
    if idx > 0 and ep < REENTRY_MIN - 1e-9:
      flags.append("reentry<65")
      rule_violations += 1

    if match == "CORRECT":
      if pnl < 0:
        correct_loss_legs += 1
        correct_loss_candles.add(cm)
      else:
        correct_win_legs += 1
    elif match == "WRONG":
      if pnl < 0:
        wrong_loss_legs += 1
      else:
        wrong_win_legs += 1

    flag_s = ",".join(flags) if flags else "-"
    print(f"{ts} {side:4} {ep:.2f} {xp:.2f} {st:8} {pnl:+.2f} {pd if pd is not None else '?'} {ad if ad is not None else '?'} {match:7} {flag_s}")

  print("---")
  print("resolved_candles", len(by_candle))
  print("correct_win_legs", correct_win_legs)
  print("correct_loss_legs", correct_loss_legs)
  print("correct_loss_unique_candles", len(correct_loss_candles))
  print("wrong_win_legs", wrong_win_legs)
  print("wrong_loss_legs", wrong_loss_legs)
  print("rule_violation_legs", rule_violations)
  if len(by_candle):
    print("correct_loss_rate_on_resolved", round(100 * correct_loss_legs / max(1, correct_loss_legs + correct_win_legs + wrong_loss_legs + wrong_win_legs), 1))


if __name__ == "__main__":
  main()
