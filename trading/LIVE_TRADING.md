# Live trading (ready, not started)

Paper bot on Fly (`btc-ai-trader-dharan`) uses the same code path as live; only `--paper` vs `--live` differs.

## Current status

| Check | Status |
|-------|--------|
| Predictor API | OK |
| Polymarket Gamma + CLOB book | OK |
| Wallet on Fly (secrets set) | OK — proxy `0x535970…7FA2`, `sig_type=1` |
| CLOB collateral | **~$1.25** — below **$20/trade** until you deposit more USDC |
| Live process on Fly | **OFF** — still running `--paper` |
| Safety gate | `LIVE_TRADING_ENABLED=1` required (only in `fly.live.toml`) |

## Same rules as paper

- 90% confidence
- Buy band 65–75¢ (ask)
- Stop-loss 55¢
- Re-entry after stop when ask returns to 65–75¢
- Up to 3 legs per 5m candle (only after stops)
- $20 per trade

## Test connectivity (no orders)

```bash
bash scripts/test_live_connectivity.sh
```

## When you want to go live

1. Deposit enough USDC on Polymarket (≥ $20 per trade + buffer).
2. Run:

```bash
bash scripts/start_live_trader.sh
```

Type `START-LIVE` when prompted. This deploys `fly.live.toml` and replaces paper with live on the same Fly app.

## Revert to paper

```bash
bash scripts/deploy_paper_scalp_fly.sh
```
