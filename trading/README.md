# BTC AI → Polymarket trader

Paper-trading bot that polls the hosted predictor and simulates 5m UP/DOWN entries on Polymarket.

## Deployed (paper)

- **App:** `btc-ai-trader-dharan` (Fly `ams`, same region as predictor)
- **Predictor:** https://btc-predictor-dharanidharan.fly.dev

## Local

```bash
cd trading
../.venv/bin/python btc_ai_autotrader.py --test    # connectivity
../.venv/bin/python btc_ai_autotrader.py --paper   # paper (default)
```

## Cloud

```bash
./scripts/deploy_trader_fly.sh
flyctl logs -a btc-ai-trader-dharan
```

State file on volume: `/app/data/ai_trader_state.json`

## Auto-redeem (every 2 trades)

After every **2** executed trades, the bot calls Polymarket’s data API for **redeemable** positions and sends a **gasless redeem** (USDC back via relayer) so outcome tokens don’t pile up and drain buying power.

- **Paper:** logs what would be redeemed (set `POLY_WALLET_ADDRESS` on Fly).
- **Live:** needs `polymarket_api.json` + `trading_wallet.json` (private key) or Fly secrets below.

```bash
fly secrets set -a btc-ai-trader-dharan \
  POLY_WALLET_ADDRESS=0xYourProxyWallet \
  POLY_API_KEY=... POLY_SECRET=... POLY_PASSPHRASE=... \
  POLY_PRIVATE_KEY=... \
  POLY_SIGNATURE_TYPE=1
```

`POLY_SIGNATURE_TYPE`: `1` = Polymarket proxy (most accounts), `2` = Safe.

## Live trading (not enabled by default)

1. **Rotate** any API keys that were pasted in chat.
2. Set Fly secrets (above) including `POLY_PRIVATE_KEY`.
3. Change `CMD` in `Dockerfile` to `--live` and redeploy.

Never commit `polymarket_api.json` or `trading_wallet.json`.
