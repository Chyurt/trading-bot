# Quick Reference

Edit settings: open `config.json` on GitHub, click the pencil icon, change a value, click Commit.
Keep the quotes and commas exactly as they are. Changes apply on the next hourly run.
If you make a typo, the bot tells you (alert + red X) and does nothing until it is fixed.

## Most-used switches

| I want to... | Change in config.json |
|---|---|
| Switch between ETFs, stocks, crypto | `"mode": "etf"` / `"stock"` / `"crypto"` / `"all"` (all = paper only) |
| Stop new buys (stops stay active) | `"paused": true` (set `false` to resume) |
| Sell everything, then stop | `"liquidate_now": true` (set back to `false` later) |
| Add money (paper) | raise `"paper_budget_usd"` |
| Add money (live) | deposit to Kraken first, then raise `"live_budget_usd"` |
| Go live / back to practice | `"trading": "live"` (also needs `"live_confirmed": true`) / `"paper"` |
| Be pickier or looser | `"agreement_threshold"`: 0.9 = 90% of the team must agree (the risk manager must always say yes). Choose agents with the `"agents"` list or in the app's AI Team tab |
| Use a smarter, pricier AI | `"model": "claude-sonnet-5-5"` (default `claude-haiku-5-5`) |
| Change what it trades | edit `"watchlist"` for that mode (crypto format: `"BTC/USD"`) |
| Smaller or larger bets | `"max_position_pct"` in that mode |
| Tighter or looser stops | `"stop_loss_pct"`, `"take_profit_pct"` in that mode |
| Limit trades per day | `"max_trades_per_day"`: any whole number 1 to 99999 (99999 = no limit) |
| Make paper tests harsher/easier | `"paper_fee_pct"`, `"paper_slippage_pct"` (simulated costs, paper mode only) |

## Where to look

- **STATUS.md**: dashboard (value, profit/loss vs "just holding", open positions, recent trades)
- **logs/trades.csv**: every trade (opens in Excel/Sheets)
- **logs/decisions.jsonl**: every agent vote and its reasoning
- **Actions tab**: run history, errors, and **Run workflow** (choose `run` or `selftest`)
- **Kraken app**: your real positions and balance

## Alerts you will get

- BOUGHT / SOLD: a trade happened, with each agent's reasoning
- Money added: you raised a budget
- Daily loss limit hit: no new buys for the day (sent once)
- AI agents are failing: Anthropic key, credit or limit problem
- Config problem / error: something needs fixing
- Weekly summary: Sundays, performance vs just holding

## Going live checklist

1. At least 4 weeks of paper trading reviewed
2. Canada: Kraken account funded + API key (no withdraw permission) saved as `KRAKEN_API_KEY` / `KRAKEN_API_SECRET`, crypto only.
3. Practice results for several weeks first
4. Config: `"trading": "live"`, ONE mode, `"live_budget_usd"` set, `"live_confirmed": true`
5. Anthropic monthly spend limit set
6. Run **selftest**, confirm it says LIVE and all PASS
7. Crypto live: budget of at least about $25

## Stop completely

`"paused": true` (keeps stop-loss protection), `"liquidate_now": true` (sells everything), or Actions tab >
Trading bot > menu (...) > Disable workflow (no protection; positions stay open until you sell on Kraken).


## The dashboard app
Open `dashboard/index.html` (demo mode) or host it with GitHub Pages (README Part 7). Everything above can be changed there and saved to the bot.

## Research and Scout
| Want to | Change |
|---|---|
| Turn new-idea search off | `"scout": {"enabled": false}` |
| Stop paying for web search | `"scout": {"web_search": false}` (Scout then finds nothing) |
| More or fewer ideas | `"scout": {"max_ideas": 1-10}` |
| Turn a research agent off | remove `catalyst`, `social` or `forecaster` from `"agents"` |

Forecast results are in `state/forecast_stats.json` and on the AI Team tab.

## Learning
| Want to | Change |
|---|---|
| Turn learning off | `"learning": {"enabled": false}` |
| Never drop agents automatically | `"learning": {"auto_bench": false}` |
| Judge agents later (safer) | raise `"learning": {"min_samples": 30}` |
| Protect an agent | add its name to `"never_bench"` |
