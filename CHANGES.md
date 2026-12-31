# 23 December 2026: fees, entries, exits and learning
Backup of the previous version: branch `backup-2026-12-23`.

- New `bot/autopsy.py`: every finished trade checked against Kraken's own tick history (best and worst point, what happened after selling, what other rules would have done).
- New `bot/exits.py`: one exit engine for fixed, volatility-based, trailing, laddered, partial and early exits. Verified equal to the live simulator on 1,006 trades.
- New `bot/deep.py`: about 760 combinations of entries, exits and timeframes on real prices since 2021, plus slow trend-holding, machine learning and walk-forward tests.
- New `bot/arena.py`: 14 virtual portfolios racing on the same live setups.
- Orders: buys wait for a small dip, targets are sold with waiting orders (0.40% instead of 0.80%). Real accounts still sell targets instantly until that is proven there.
- After a loss: no re-buying that coin for 6 hours and only on a new setup. Three losses in a row rest a strategy for 12 hours.
- Risk limits now -1.5% a day, -4% a week, -6% from the peak, 1% across open trades, also for active practice.
- Exact fee tracking, true break-even price and after-fee results for every open trade. With a real account, fees come from Kraken per coin and buying stops if they can't be confirmed for 24 hours.
- Dashboard: Quant tab split into Now, Race, Why it lost, Fees and Studies.
- Fixed: the first version of the "re-buying after a stop" test used information from the future. Corrected before anything relied on it.

# 22 December 2026, evening
- New: active practice mode (practice money only) and a longer coin list.
- Fixed: 1h and 4h candles now stream too; the first check waits for the feed.

# Changes, 22 December 2026 (engine 2.0)

## Trend following, version 2 (2026-12-31)

- Buys only while Bitcoin closes above its 100-day average. In tests, buying while it was below lost money in every period.
- New stops, checked about every 2 minutes: sell 10% under cost, and once a coin has been up 10% it is sold before it can turn into a loss.
- Uses the 20, 30, 60 and 90-day trends. The 5 and 10-day ones traded too often for Kraken's fees; the 150 to 360-day ones added little.
- History test, 2018-08 to 2026-11, Kraken fees: +19% a year with a worst drop of 22% (before: +13% and 35%). Taking profit early was tested and mostly made it worse.

## Trend following replaces day trading (2026-12-23)

- The main strategy is now daily trend following on the 5 most traded coins, after Zarattini, Pagani & Barbon (2025), "Catching Crypto Trends". Files: `bot/trend.py` (rules and history test), `bot/trend_run.py` (trading).
- History test on real daily prices with Kraken fees, 2018-08 to 2026-11: +13% a year, worst drop 35%. It lost 14% in the last 14 months of that, while Bitcoin lost 47%.
- Day trading is off for the account. To bring it back, set `"engine": "quant"` in config.json. The version before this change is on the branch `backup-before-trend`.
- Real money stays blocked until 60 days of practice, and stops buying 25% below the peak.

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
