# Trading bot status

- **Updated:** 2026-12-22T01:17:58+00:00 UTC
- **Trading:** PAPER (practice money, with simulated fees and slippage)
- **Mode:** crypto
- **State:** running
- **Votes needed to buy:** 50% of the 11 agents on the committee

## Accounts

| Mode | Put in | Value now | Profit/loss | Bot % | Just holding % |
|---|---|---|---|---|---|
| crypto | $100.00 | $100.10 | +0.10 | +0.1% | -4.0% (BTC/USD) |

## Open positions

- **ONDO/USD** (crypto): 244.239 bought at 0.16, stop 0.15, target 0.16

## Latest notes

- crypto: Quant scan: 103 coins, 26 setups, 1 passed. Market bear_trend. Bought ONDO/USD.

## Recent trades

| Time | Mode | Symbol | Side | USD | P/L | Why |
|---|---|---|---|---|---|---|
| 2026-12-22T01:17 | crypto | ONDO/USD | buy | 38.08 |  | order_book_imbalance in bear_trend market: 2.6x more buy tha |
| 2026-12-22T01:15 | crypto | GEN/USD | sell | 21.04 | 2.14 | take-profit |
| 2026-12-22T00:56 | crypto | GEN/USD | buy | 18.9 |  | momentum in bull_trend market: +9.96% in the last hour; RSI  |
| 2026-12-22T00:49 | crypto | GEN/USD | sell | 18.78 | 2.09 | take-profit |
| 2026-12-21T23:15 | crypto | GEN/USD | buy | 16.69 |  | momentum in bull_trend market: +2.38% in the last hour; RSI  |
| 2026-12-21T23:14 | crypto | TRUST/USD | sell | 28.56 | -0.17 | time exit: 8.0h held, setup horizon is 8h and it has not wor |
| 2026-12-21T15:14 | crypto | TRUST/USD | buy | 28.73 |  | relative_strength in vol_expansion market: up 7.1% in 4h vs  |
| 2026-12-21T15:08 | crypto | ICNT/USD | sell | 26.98 | -0.92 | thesis invalid: closed below 0.448789 (breakout setup) |

Full history: `logs/trades.csv` (trades) and `logs/decisions.jsonl` (every agent vote and reason).
Help: see `QUICK_REFERENCE.md`.
