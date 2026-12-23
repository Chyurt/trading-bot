# 22 December 2026, evening
- New: active practice mode (practice money only) and a longer coin list.
- Fixed: 1h and 4h candles now stream too; the first check waits for the feed.

# Changes, 22 December 2026 (engine 2.0)

## What the audit found (real logs, 20 to 22 December)
- 16 buys, 3 of 17 sells profitable, account $100.00 to $90.30.
- 481 tracked setups: average -1.46% after the fees assumed then, about -0.72% before fees (95% range -1.23% to -0.05%).
- Setups scored as having positive expected return did worst (about -3% each): the starting win probabilities were too optimistic.
- Fees were set to 0.25% per side. Kraken's entry tier is 0.40% / 0.80%.
- 143 of 190 scans analysed 0 coins: scanning stopped while a position was open or after the daily loss limit.
- Early "thesis invalid" exits were traded but never measured, so results and tracking did not match.
- 10 of 16 bought setups were recorded as taken; the rest were mislabelled.
- Practice fills used the last traded price instead of the bid and ask.

## Changed
- `bot/strategies.py` new: one shared set of features, strategies, exits and costs for testing, shadow, practice and live.
- `bot/lab.py` new: history test, purged validation, stress tests, model comparison, benchmarks.
- `bot/stream.py` new: WebSocket feed, checksum-verified order books, instant stop alerts, order-flow measurement, latency.
- `bot/quant_run.py` rewritten: shadow book, promotion rules, resting orders, risk limits, funnel with a reason for every rejection.
- `bot/kraken.py`: post-only orders with auto-expiry, partial fills, real fee tier. `bot/broker.py`: fills at bid/ask.
- `bot/loop.py`: checks every minute with the feed on, wakes on stops, starts the history test itself.
- Dashboard: new Quant tab, risk and fee settings.
- Kept: AI committee, swing style, stocks and ETFs, alerts, learning, previous strategies (shadow only), all settings and history.

## Data files
Old statistics stay in `state/quant_stats.json`. New ones: `state/shadow_*.json`, `funnel.json`, `lab_report.json`, `micro_stats.json`, `stream.json`, `logs/research/*.jsonl`. No conversion is needed.

## To go back
Set `"engine": "committee"` under modes > crypto in config.json, or restore an earlier commit in GitHub.
