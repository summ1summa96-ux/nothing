# Stop-loss cash-out & duplicate-trade shields

## What “cash out” means on Polymarket

You do **not** withdraw USDC from the wallet manually while a 5m market is open. You **sell your outcome shares** on the CLOB (Central Limit Order Book):

1. **Buy** → spend USDC, receive conditional tokens (e.g. “BTC Up” for that 5m window).
2. **Cash out / exit** → post a **SELL** order; a buyer pays USDC and takes your tokens.
3. **Hold to resolution** → winning side redeems at $1/share; losing side → $0.

The bot uses `py-clob-client-v2` **quick FOK** orders for both sides:

- **Buy:** refresh USDC allowance → FOK at `ask + slip` (2¢ / 5¢ / 8¢ retries, 0.15s apart)
- **Sell (cash out):** refresh conditional allowance → FOK at `bid − slip` (same retry pattern)

Env: `QUICK_EXEC_RETRIES`, `QUICK_EXEC_RETRY_DELAY`

## Shield 1 — One trade per 5m candle

**Problem:** The bot placed two live orders on the same candle when the first order failed or retried inside the 90–120s window.

**Fix:** As soon as we commit to a live trade, we append `candle_open_ms` to `traded_candles` **before** sending the buy. No retries on that candle even if the order fails.

- Skips for low confidence / high price **still retry** until the window ends (those are not trades).
- Missing Polymarket market still marks the candle so we do not spin forever.

## Shield 2 — Stop-loss at 55¢

**Rule:** For each `OPEN` live position, poll every **0.25s** (dedicated thread **and** main loop while OPEN). **Cash out** when **Polymarket UI mid** and/or **sellable bid** is **≤ `STOP_LOSS_PRICE`** (default **55¢**), then urgent FOK sell with wider slip retries.

**What we monitor:** Both the **UI button price** (mid) and the **bid** you receive on exit — either at/below 55¢ triggers a sell.

### Can this run in “microseconds”?

**No — not realistically.**

| Step | Typical latency |
|------|-----------------|
| HTTP GET order book | ~50–300 ms |
| Sign + POST FOK sell | ~100–500 ms |
| Main loop `POLL_INTERVAL` | default **1 s** |

Best case: **~0.5–2 seconds** from price breach to order submitted. That is still much faster than holding a wrong side to $0 at resolution.

Tuning: set `POLL_INTERVAL=0.5` on Fly if you want faster checks (more API load).

### Opinion on this approach

**Pros**

- Cuts tail risk when your side collapses early (e.g. bought at 70¢, bid falls to 30¢).
- Addresses yesterday’s pattern: expensive wrong-side entries that trended against you before resolution.
- Complements the entry filter (`MAX_EDGE_PRICE` 76¢) — entry limits cost; stop-loss limits damage after entry.

**Cons / caveats**

- **FOK sells can fail** if the book is thin; you may need a second attempt on the next poll.
- **50¢ is arbitrary:** you can be stopped out on a brief dip then the market recovers (whipsaw).
- **Spread:** bid can be below midpoint; stop triggers on **bid**, which is correct for exit but can feel “early”.
- **Not a guarantee:** in a fast crash, bid may jump from 55¢ to 20¢ between polls — you still lose more than “10¢ under 50”.
- **Old positions** without `token_id` in state are backfilled from `candle_open_ms` + `side` when possible.

**Verdict:** Shield 1 is essential (fixes a real bug). Shield 2 is a reasonable risk control for small bankrolls ($2/trade); keep `STOP_LOSS_ENABLED=1` and review logs for `STOP-LOSS` / `Cash out SELL` lines.

## Trade size

Default **`TRADE_SIZE_USDC=2.00`** (was $5) so ~$3 wallet can place one trade plus gasless redeem buffer.

## Env vars (Fly `fly.toml`)

| Variable | Default | Meaning |
|----------|---------|---------|
| `TRADE_SIZE_USDC` | `2.00` | USDC per buy |
| `STOP_LOSS_PRICE` | `0.50` | Sell when best bid below this |
| `STOP_LOSS_ENABLED` | `1` | `0` to disable |
| `POLL_INTERVAL` | `1.0` | Seconds between loop iterations |

## Log lines to watch

```text
[TRADE] STOP-LOSS: UP bid 42¢ < 50¢ (entry 71¢)
[TRADE] Cash out SELL: 0x… @ ~42¢
[TRADE] Stop-loss closed btc-updown-5m-… est pnl $-0.58
```

Deploy: `cd trading && flyctl deploy -a btc-ai-trader-dharan`
