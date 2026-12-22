# Trading bot status

- **Updated:** 2026-12-22T04:17:47+00:00 UTC
- **Trading:** PAPER (practice money, with simulated fees and slippage)
- **Mode:** crypto
- **State:** running
- **Votes needed to buy:** 50% of the 11 agents on the committee

## Accounts

| Mode | Put in | Value now | Profit/loss | Bot % | Just holding % |
|---|---|---|---|---|---|
| crypto | $100.00 | $95.50 | -4.50 | -4.5% | -2.0% (BTC/USD) |

## Open positions

- **GRASS/USD** (crypto): 147.482 bought at 0.32, stop 0.32, target 0.33

## Latest notes

- crypto: Quant scan: 107 coins, 13 setups, 1 passed. Market range. Bought GRASS/USD.

## Recent trades

| Time | Mode | Symbol | Side | USD | P/L | Why |
|---|---|---|---|---|---|---|
| 2026-12-22T04:17 | crypto | GRASS/USD | buy | 47.88 |  | volatility_expansion in vol_expansion market: volatility squ |
| 2026-12-22T04:10 | crypto | GEN/USD | sell | 10.2 | -0.66 | thesis invalid: closed below 0.0330799 (trend_continuation s |
| 2026-12-22T03:50 | crypto | GEN/USD | buy | 10.86 |  | trend_continuation in vol_expansion market: 1h uptrend intac |
| 2026-12-22T03:20 | crypto | ONDO/USD | sell | 36.58 | -0.78 | thesis invalid: closed below 0.153667 (order_book_imbalance  |
| 2026-12-22T02:55 | crypto | ONDO/USD | buy | 37.36 |  | order_book_imbalance in bear_trend market: 3.0x more buy tha |
| 2026-12-22T02:05 | crypto | GEN/USD | sell | 17.93 | -1.8 | stop-loss |
| 2026-12-22T01:40 | crypto | GEN/USD | buy | 19.73 |  | order_book_imbalance in bull_trend market: 16.4x more buy th |
| 2026-12-22T01:32 | crypto | ONDO/USD | sell | 36.75 | -1.33 | thesis invalid: closed below 0.153013 (order_book_imbalance  |

Full history: `logs/trades.csv` (trades) and `logs/decisions.jsonl` (every agent vote and reason).
Help: see `QUICK_REFERENCE.md`.
