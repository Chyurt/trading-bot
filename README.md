# START HERE: Complete Setup Guide (on a PC)

You will build a trading bot that runs by itself on GitHub's free servers. About 45 minutes, no coding.
Do the steps in order. Every link is clickable.

**What it is:** a team of 11 agents (4 free rule checks and 7 AI agents, including research agents that read news,
SEC filings and Reddit, and a Forecaster) votes on each trade. A buy only happens if 90% agree, which means
all but at most one. A Scout also searches the web daily for new ideas, and the bot scores its own agents over time. Safety rules written in plain code sit on top and the
AI cannot override them. It starts in **paper mode** (practice money, no real risk). You switch to real
money later (Part 6).

> **Honest expectations:** most trading bots lose money, and simply holding an index fund usually beats them.
> Treat the $20 as tuition. The bot shows "just holding" next to its own results so you can see the truth.

---

## Part 0: What you need

- A PC with a web browser, and about 45 minutes
- An email address and phone (for sign-ups)
- A credit/debit card for a few dollars of AI credit (Part 1, step 2)
- The `trading-bot.zip` file you downloaded from Claude. Unzip it (right-click > Extract All).

---

## Part 1: Create your accounts

### 1. No broker account needed for practice
Practice mode uses free public prices (Kraken for crypto, Yahoo for stocks and ETFs) and pretends the trades, so you do not
need Alpaca or any broker account to start. A broker account (Kraken) is only needed later for real money.

### 2. Anthropic (the AI)
1. Go to https://console.anthropic.com and sign up.
2. **Billing:** add $5 to $10 of credit (Settings > Billing).
3. **Limits:** Settings > Limits > set a **monthly spend limit** (for example $10). This is your safety net.
4. **API Keys:** https://console.anthropic.com/settings/keys > **Create Key**. Copy it into your note.

Expected cost: about $3 to $10 per month with all three modes running. Check the console after week one.

### 3. GitHub (where the bot lives, free)
1. Go to https://github.com/signup and create an account. Verify your email.

### 4. Alerts: choose Telegram (recommended) and/or email

**Telegram:**
1. Install Telegram on your phone and PC: https://telegram.org/apps
2. In Telegram open a chat with **BotFather**: https://t.me/BotFather
3. Send `/newbot`, pick a name and a username ending in `bot`. BotFather replies with a **token**
   (looks like `123456789:ABC...`). Copy it into your note.
4. Open your new bot in Telegram and send it any message (for example "hi").
5. In your PC browser open this address, replacing `YOUR_TOKEN` with your token:
   `https://api.telegram.org/botYOUR_TOKEN/getUpdates`
   Find `"chat":{"id":` followed by a number. That number is your **chat id**. Copy it.

**Email (Gmail):**
1. Turn on 2-Step Verification: https://myaccount.google.com/security
2. Create an App Password: https://myaccount.google.com/apppasswords (name it "trading bot").
   Copy the 16-character password. Use this, never your normal password.

---

## Part 2: Create your private GitHub repository

1. Go to https://github.com/new
2. Repository name: `trading-bot`
3. Choose **Private**. (Important. It keeps your trade history to yourself and avoids GitHub's inactivity pause.)
4. Click **Create repository**.

## Part 3: Upload the files

1. On the new empty repo page click the link **uploading an existing file**.
2. Open your unzipped `trading-bot` folder. Select **everything inside it** (the `bot` folder, `state`,
   `logs`, `config.json`, `requirements.txt`, `README.md`, `QUICK_REFERENCE.md`, and `.gitignore`) and
   drag it into the browser window.
   - **Do not upload `trade.yml` here.** It goes somewhere special in step 4.
   - Can't see `.gitignore`, or the `state`/`logs` folders look empty? That's fine. Hidden files are optional.
3. Wait for the upload to finish, then click **Commit changes**.
4. Check: click into the `bot` folder in GitHub. You should see **11 files** (`__init__.py`, `agents.py`,
   `broker.py`, `data.py`, `ledger.py`, `main.py`, `notify.py`, `report.py`, `risk.py`, `selftest.py`,
   `settings.py`).

## Part 4: Add the schedule file

GitHub only reads schedule files from one special folder, so we create it by typing the path.

1. On your repo page click **Add file > Create new file**.
2. In the file name box type exactly: `.github/workflows/trade.yml`
   (When you type each `/`, GitHub turns it into a folder.)
3. Open `trade.yml` from your unzipped folder with Notepad. Select all (Ctrl+A), copy (Ctrl+C).
4. Paste into the big GitHub text box (Ctrl+V). Click **Commit changes**, then **Commit changes** again.

## Part 5: Settings, secrets, and first run

### 5a. Let the bot save its memory
Repo **Settings** > **Actions** > **General** > scroll to **Workflow permissions** >
choose **Read and write permissions** > **Save**.

### 5b. Add your secrets
Repo **Settings** > **Secrets and variables** > **Actions** > **New repository secret**.
Add each one. The **Name** must match exactly (capitals and underscores):

| Name | Value |
|---|---|
| `ANTHROPIC_API_KEY` | Anthropic key |
| `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` | Optional. Free Reddit app keys for more reliable Reddit data |
| `TELEGRAM_BOT_TOKEN` | Telegram token (if using Telegram) |
| `TELEGRAM_CHAT_ID` | Telegram chat id (if using Telegram) |
| `EMAIL_USER` | your Gmail address (if using email) |
| `EMAIL_PASS` | the 16-character app password (if using email) |
| `EMAIL_TO` | where alerts should be sent (if using email) |

Secrets are hidden once saved. That is normal. Never put keys in the code files or paste them in chat.

### 5c. Run the self-test
1. Click the **Actions** tab. If asked, click **I understand my workflows, enable them**.
2. Click **Trading bot** on the left > **Run workflow** (right side) > set **action** to `selftest` > green **Run workflow**.
3. Wait about a minute, refresh. Green check = it ran. You should also get an alert listing
   PASS or FAIL for the market data, the AI, and the alerts.
4. Fix any FAIL (the message says what is wrong), then run the self-test again until everything passes.

### 5d. First real run
Same button, but leave **action** on `run`. Then open `STATUS.md` in your repo. That is your dashboard.
From now on it runs by itself every hour.

---

## Scanning 100+ coins
In crypto mode the bot scans the most traded coins on Kraken at every check (`"universe_size"` in `config.json`, 120 by default, changeable in the app under Settings > Coins to scan; 0 means only your watchlist). Stablecoins and tiny coins are skipped, and for real money only coins you can actually buy in your Kraken account are scanned. The free trend checks run on every coin, and a coin in its own downtrend is dropped before any paid AI call. Paid AI calls are capped (`"ai_budget"`: 25 per check and 2,500 per day, roughly a couple of dollars at most) so a busy market cannot run up your bill. The Live tab shows how many coins were scanned and which ones came closest to a buy.

## Always on (checks every 5 minutes, all day)
The **Live** tab in the app shows what the bot is looking at and doing: each coin's price, how many agents say buy and who said no, plus a feed of every check, buy, sell and Scout idea (it updates about every 5 minutes).

The workflow keeps one run alive for about 5 hours, checks the market every 5 minutes, and starts the next run just before it
ends, so there is no gap. An hourly timer is only a backup. Each check looks at stop-loss and take-profit, and the whole AI team votes at every check. A vote at every check costs more Anthropic credit
when the cheap trend checks pass, so watch your usage for the first days. To vote less often, set `"vote_every_check": false` under `"loop"` and use "Team meets every" in Settings. The settings are in `config.json` under `"loop"`
(`every_minutes`, `run_hours`, `commit_every_minutes`); set `"enabled": false` to go back to one check per hour.

**Free minutes:** GitHub gives public repositories unlimited free run time. A private repository only gets about 2,000 minutes
a month, which this mode uses in about a day and a half. For always-on use, make the repository public (your keys stay secret
in GitHub Secrets; the trade history and balance become visible to anyone).

## Part 6: What happens next, and going live

**Everyday:** you get an alert for every trade and a weekly summary on Sundays. Open `STATUS.md` any time.
Expect many quiet days: nearly all agents must agree before it buys.

**Test period:** run paper mode for at least 4 to 8 weeks. Compare the three accounts (ETF, stock, crypto)
against "just holding" in `STATUS.md`.

**Paper mode is built to be realistic.** practice fills happen at the plain market price, so the bot charges fees, slippage and regulatory
charges to its own books: a 0.25% crypto fee each way, slippage on every fill
(0.05% stocks/ETFs, 0.1% crypto), and a small regulatory fee on stock sales. The bot's own numbers in
`STATUS.md` are the realistic ones. Things it cannot simulate: dividends and the exact
price you would get in a fast market. Change the costs in `config.json` under `paper_fee_pct` and
`paper_slippage_pct`.

**Adding "fake" money in test mode:** edit `config.json`, raise `"paper_budget_usd"` (for example 20 to 100),
Commit. The bot adds the difference to its practice balance on the next run and alerts you.

**Going live with real money** (only after a good paper run, and only money you can afford to lose).
Not a financial advisor: most trading bots lose money. Start with a small amount.

*Real money is crypto only, on Kraken* (it works for Canadians and allows automatic orders). Stocks and ETFs stay in practice mode.
1. Open and verify a Kraken account (kraken.com), deposit Canadian dollars, and read Kraken's Canadian rules
   (net purchase limits for some coins, loss limits, suitability warnings). They can restrict automatic buying.
2. Kraken > Settings > API > Create key. Tick ONLY: *Query funds*, *Query open orders & trades*,
   *Query closed orders & trades*, *Create & modify orders*. **Never tick Withdraw funds.**
3. In your private `trading-bot` repository: Settings > Secrets and variables > Actions, add `KRAKEN_API_KEY` and
   `KRAKEN_API_SECRET`.
4. Edit `config.json`: `"trading": "live"`, `"mode": "crypto"`, `"live_budget_usd"` (US dollars; the bot converts),
   `"live_confirmed": true`. If your Kraken balance is in US dollars set `"kraken": {"quote": "USD"}`.
5. Run the **selftest** and check the Kraken lines all say PASS (they confirm your coins can be traded, the key works and
   may place orders, using a test order that is not placed). Then Commit. Start with the minimum, for example $25.
6. **Add money later:** deposit into Kraken, then raise `live_budget_usd`. Kraken's minimum order is small (about $1 to $10 per coin).
Fees are about 0.26% per trade, and the price you get is slightly worse than the last price. The bot only trades coins in your crypto watchlist that Kraken offers you.

The bot only sells what it bought itself. Anything else in your Kraken account is left alone.

**Crypto at $20:** Kraken's minimum crypto order is small (a few dollars), so crypto mode puts roughly half the account in
one position. Fine for a paper test. For real money, use a bigger budget first.

---

## Part 7: The dashboard app (phone friendly, nothing to install)

The bot comes with a one-page app that shows balances, profit versus just holding, open positions, every trade, what each AI voted and why, and lets you change settings. Saving a setting updates the bot's `config.json` for you. It also has an Install bot button, so you can skip most of Parts 3 and 4 and use it from your phone.

1. Open `dashboard/index.html` from this folder in your browser to try it. It starts in demo mode with made-up numbers.
2. To get a link that works on any device: on https://github.com/new make a **public** repository called `trading-dashboard`. Choose Add file > Upload files and upload only `index.html`. Then Settings > Pages > Deploy from a branch > main > Save. After a minute it is live at `https://YOUR-USERNAME.github.io/trading-dashboard/`. On iPhone: Share > Add to Home Screen.
   The public repository holds only the app. It contains no keys and none of your data.
3. In the app tap Connect my bot. It opens GitHub's token page with the right permissions filled in: Contents, Actions and Workflows set to Read and write, Secrets set to Read-only, limited to your private bot repository. Copy the token and paste it into the app. It is stored only in that browser.
4. On the Status tab press Install bot, then add your keys as secrets (Part 5b; GitHub does not allow an app to add secrets for you), then press Run self-test.

Keep your bot repository private. If you lose a device, delete the token at https://github.com/settings/personal-access-tokens.

## Research agents and the Scout

Beyond the chart, three AI agents now dig into facts:

- **Catalyst researcher** reads web news, SEC filings (company events, insider buying and selling, share offerings) and the next earnings date. It must cite at least 2 specific facts with sources to vote buy. Opinions and hype do not count.
- **Social buzz analyst** reads Reddit and StockTwits. It is trained to distrust sudden hype and pump-and-dump patterns.
- **Forecaster** combines everything into a probability that the price rises (it needs 60% or more, plus 2 cited facts, to vote buy). Every forecast is saved and scored a week later against the real price, and the Forecaster is shown its own track record so it can calibrate. The dashboard shows the score, so you can see whether it is any good.

**The Scout** runs about once a day per type. It uses live web search (news, analyst notes, Reddit and X discussion that search engines pick up) to find assets with a specific upcoming catalyst. Each idea is checked automatically: it must be a real, listed asset (a Kraken pair for crypto), not OTC, not a penny stock, not leveraged or inverse, with enough volume. Survivors join the team's list for 7 days and then face the normal vote and all the hard risk rules. The Scout can only propose; it can never place a trade.

What to know:
- Web search costs about 1 cent per search through your Anthropic account (default cap: 6 per type per day, so at most roughly $5 a month if all three types are on). The extra agents and extra ideas also raise the AI bill. If web search is not enabled for your account, the Scout alerts you once a day and the bot keeps trading your watchlist. Web search may need to be enabled in the Anthropic Console settings.
- X (Twitter) has no free data feed, so it is not read directly. Reddit often blocks traffic from cloud servers. For reliable Reddit data, create a free "script" app at https://www.reddit.com/prefs/apps and add the secrets `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET` (optional). Any source that fails is skipped, and the self-test tells you which ones work.
- Research can make decisions better informed, but it does not make them reliably right. Professionals with far more data struggle to beat the market, and a forecast score near a coin flip is common. Judge it by the Forecast accuracy numbers after 30 or more scored forecasts, not by a good story. Keep practicing before using real money.

## How the bot learns

The AI models themselves never change, so the bot cannot "get smarter" by trading. What it can do:

1. **Agent scorecards.** Every agent's vote is saved and checked against the price 7 days later. The AI Team tab shows each agent's "edge": how much better its buy picks did than everything it looked at.
2. **Dropping weak agents.** An agent with at least 30 buy votes (adjustable) whose picks did clearly worse than chance is dropped from the team and you get an alert. You can reinstate it from the AI Team tab. The risk manager is never dropped. Good agents are not promoted automatically, because chasing past luck is how small accounts get hurt.
3. **Lessons.** After each closed trade an AI writes a short post-mortem, only when the result had a clear cause. The risk manager, forecaster and devil's advocate see the last few as anecdotes, not rules.
4. **Forecast scoring** (see Research agents above).

Be realistic: with a small account, results are mostly noise for months. Expect to need 50 or more scored trades before any pattern means much. Learning makes the team better calibrated and removes dead weight; it does not guarantee profit. Turn it off in Settings > Learning.

## Canadian and US dollars

The bot's books and all trades are in US dollars. In the app, Settings > Currency lets you show balances in Canadian dollars (default) or US dollars, with the other currency on a second line, for example $89.29 CAD and under it $63.78 USD. The rate is fetched when the app opens and every 5 minutes. Free rate sources update about once a day, so it is a close estimate, not your bank's rate. Moving real CAD into USD costs a conversion fee that the app does not simulate. Telegram and email alerts still show US dollars.

## The AI team (15 agents to choose from)

The team has 15 members to choose from: 4 plain-code checks (market regime, trading costs, volume, portfolio overlap) that cost nothing, and 11 AI agents. By default 11 are on, including the three research agents below. Turn the rest on or off in the AI Team tab. A buy needs the agreement percentage you set, and the risk manager must always agree. More AI agents is not automatically better, because they read the same data and tend to agree. Each AI agent adds roughly one fifth to your AI bill.

## Adjusting the trade limit

`"max_trades_per_day"` in `config.json` is a runaway guard on how many agent-decided trades a mode can make in
one day. Set any whole number from **1 to 99999** (99999 = effectively no limit). It counts buys and
agent-decided sells. Stop-loss, take-profit and `liquidate_now` sales are never blocked by it.

---

## Stopping the bot

| I want to... | Do this in config.json |
|---|---|
| Stop new buys but keep stop-loss protection | `"paused": true` |
| Sell everything the bot holds, then stop | `"liquidate_now": true` (stocks/ETFs sell when the market is open) |
| Stop completely, no protection | Actions tab > Trading bot > ... > Disable workflow (positions stay open; sell them yourself on Kraken) |

---

## Safety rules (built in, the AI cannot override)

- Per-trade cap (`max_position_pct`), a limit on open positions, and a 10% cash reserve.
- Automatic stop-loss and take-profit on every position, checked every hour.
- Daily loss limit (5%) pauses new buys for the day.
- No leverage, no options, no shorting.
- Live mode is locked behind `live_confirmed` and runs one mode only.
- An AI error or confusing answer counts as "hold", never a buy. If every agent fails you get an alert.
- Every decision and each agent's reasoning is logged in `logs/decisions.jsonl`.

**Limits to know about:** stops are checked hourly by the bot (not placed at the broker), so a fast crash can
gap past a stop. Stocks/ETFs trade only in US market hours. The free data feed covers one exchange (IEX), so
prices can differ slightly from the full market. GitHub's scheduler can run several minutes late. Check the tax
rules where you live. This is not financial advice.

---

## Using it from your iPhone (after setup)

- Alerts: Telegram.
- Dashboard and settings: GitHub app or Safari. Open `STATUS.md` to view; `config.json` > pencil icon > Commit to change.
- Run now / selftest: Safari at github.com > Actions tab > Trading bot > Run workflow.
- Your real balance: the Kraken app.

---

## Troubleshooting

| What you see | What to do |
|---|---|
| Not sure if anything is wrong | Run the **selftest** action. It names the exact problem. |
| Red X, "Missing secrets" | A secret name is misspelled or missing (Part 5b). |
| Red X at "Save state and logs" | Settings > Actions > General > Workflow permissions must be **Read and write** (Part 5a). |
| "CONFIG PROBLEM" | A typo in `config.json` (usually a missing comma or quote), or live mode is locked. The message gives the line. |
| "AI agents are failing" alert | Check Anthropic: key correct, credit available, spend limit not reached. |
| Telegram/email silent | Re-check token/chat id or app password. Selftest tests delivery. |
| "Market closed, nothing to do" | Normal for stocks/ETFs outside US market hours and weekends. |
| No trades for days | Normal. Needing about 90% of the agents to agree makes it very selective. You can lower it in Settings (AI Team tab). |
| "buy blocked: order would be $x, below the minimum" | Budget too small for that mode's minimum order (see crypto note). |
| Workflow stopped running | Actions tab > Trading bot > enable it. Keep the repo **Private**. |
| Anything else | Copy the error from the Actions log and paste it to Claude. Never paste your keys. |


## The trading engine (crypto, day-trader style)

**How a strategy earns the right to trade.** Every setup from every strategy is followed to its real result as a *shadow trade*, with no money. The practice account only trades a strategy version that has passed the history test (below) or has at least 80 shadow trades, spread over 30 separate 3-hour periods, whose average is clearly above zero after fees. Strategies that start losing are suspended again. If nothing has earned it, the account waits.

**Active practice** (`active_practice` under modes > crypto, or Settings). Practice money only. The bot also trades strategies that have not proven themselves, about $10 at a time, within the normal risk limits. Strategies that clearly lose after 80 shadow trades are still suspended. It is ignored completely when real money is on. With `active.loss_limits` set to false, the daily, weekly and drawdown limits are off for practice money. Every trade still has its own stop.

**Strategies.** A: momentum breakouts and pullbacks. B: mean reversion. C: volatility breakouts. F: relative strength. Each runs on 15-minute, 1-hour and 4-hour charts in two versions. D (order-book pressure) is measured live and reported, but does not trade. E (pairs trading) is off because it needs short selling. The 12 strategies from the previous version are still followed as shadow trades (names starting with "old").

**Costs.** Kraken's entry tier: 0.40% when an order waits in the book, 0.80% when it fills at once. Entries normally use waiting orders; exits always fill at once. With real money the bot reads your actual rate.

**Risk limits** (Settings > Per-type settings > Crypto): 0.25% of the account per trade (0.50% at most), 1% across all open trades, no new buys after -1.5% in a day, -4% in a week, or -6% from the peak. No leverage, no averaging down. Pause stops new buys and pulls waiting orders while open trades stay protected. Sell everything closes all trades.

**History test.** Real 15-minute prices since 2021 from Binance's public archive, including coins that collapsed. Strategy versions are chosen on the first 80% of the period and graded on the last 20%. A pass needs a profit in all three periods, 50+ trades, a 95% range above zero, a deflated Sharpe of 0.90 or more, and survival with doubled slippage. It runs by itself after an update and weekly, or from Quant > Run backtest.

**Live feed.** Kraken WebSocket prices, candles and order books. Crossing a stop or target wakes the bot at once. If the feed drops, it reconnects and uses normal requests meanwhile.

**Real money** stays off until you turn it on, and even then a strategy needs 500 shadow trades over at least 30 days with a clearly positive average.

After an update, cancel the running job in GitHub (Actions > running job > Cancel run) and start a new one (Run workflow, action = run).
