"""Entry point. Runs once per invocation (GitHub Actions calls it every hour)."""
import json
import os
import sys
import time

import pandas as pd

from . import agents, data, forecast, learn, notify, report, research, risk, scout, settings
from .ledger import (Ledger, iso, log_activity, log_decision, log_equity, log_trade, now, parse,
                     write_heartbeat)


AGENT_LABEL = {"regime": "Market trend", "cost": "Costs", "liquidity": "Volume", "correlation": "Overlap", "technical": "Technicals",
               "quant": "Quant", "fundamentals": "Fundamentals", "macro": "Macro", "research": "Research", "catalyst": "Catalysts",
               "social": "Social buzz", "sentiment": "News mood", "forecaster": "Forecaster", "contrarian": "Devil's advocate", "risk": "Risk"}


def expected_costs(cfg, mcfg):
    """Typical trading costs for this mode, as fractions (used by the cost agent, and in paper mode)."""
    slip = float(mcfg.get("paper_slippage_pct", cfg.get("paper_slippage_pct", 0.05))) / 100
    fee = float(mcfg.get("paper_fee_pct", 0)) / 100
    return {"slippage": slip, "fee": fee, "sell_fee": float(mcfg.get("paper_sell_fee_pct", 0)) / 100}


def sim_costs(cfg, mcfg, trading):
    """Paper mode only: practice fills are at the plain market price, so the bot charges
    them to its own books. Returns (slippage, buy_fee, sell_fee) as fractions."""
    if trading != "paper":
        return 0.0, 0.0, 0.0
    c = expected_costs(cfg, mcfg)
    return c["slippage"], c["fee"], c["fee"] + c["sell_fee"]


def sell(mode, trading, led, broker, sym, price, why, agent_initiated=False, sim=(0.0, 0.0, 0.0)):
    """Sells what the bot bought. Returns True if the position is gone from the bot's books."""
    pos = led.d["positions"][sym]
    try:
        res = broker.sell(sym, pos["qty"])
    except Exception as e:
        notify.send(f"{mode}: SELL ERROR {sym}", f"{type(e).__name__}: {e}\nThe bot will retry next run.")
        return False
    if res == "missing":
        led.close(sym, price)
        led.save()
        log_trade({"time": iso(), "trading": trading, "mode": mode, "symbol": sym, "side": "sell",
                   "qty": pos["qty"], "price": price, "usd": "", "pnl_usd": "",
                   "reason": "position not found at broker; removed from bot records"})
        notify.send(f"{mode}: {sym} not found at broker",
                    f"The broker holds no {sym}. Did you sell it by hand? It was removed from the bot's records.")
        return True
    if not res:
        notify.send(f"{mode}: SELL FAILED {sym}", "Order did not fill. The bot will retry next run.")
        return False
    fill, qty = res
    net = fill * (1 - sim[0]) * (1 - sim[2])   # after simulated slippage and fees (paper only)
    pnl = led.close(sym, net)
    if mode == "crypto":
        from . import quant_run
        quant_run._fee(led, now().timestamp(), qty * fill * sim[2], "taker", qty * fill)
        led.d.setdefault("exits", []).append({"t": now().timestamp(), "sym": sym, "strategy": pos.get("strategy"), "pnl": round(pnl, 4), "why": why[:40]})
    learn.postmortem(sym, mode, pos["entry_price"], net, pnl, pos.get("why", ""), why)
    if agent_initiated:
        led.d["trades_today"] = led.d.get("trades_today", 0) + 1
    led.save()
    log_trade({"time": iso(), "trading": trading, "mode": mode, "symbol": sym, "side": "sell",
               "qty": qty, "price": fill, "usd": round(qty * net, 2), "pnl_usd": round(pnl, 2), "reason": why})
    note = " (after simulated fees and slippage)" if trading == "paper" else ""
    log_activity("sell", f"SOLD {sym} at {fill:,.4f}: {why[:160]} (profit/loss {pnl:+.2f} USD)", symbol=sym, mode=mode)
    notify.send(f"{mode}: SOLD {sym} ({pnl:+.2f})",
                f"Sold {qty:.6g} {sym} at {fill:.2f}. Reason: {why}\nProfit/loss: {pnl:+.2f} USD{note}")
    return True


def run_mode(mode, cfg, trading, market, broker, client, allow_new=True, liquidate=False):
    mcfg, live = settings.effective_mode(cfg, mode), trading == "live"
    day = bool(mcfg.get("day_trading"))
    iv = int(mcfg.get("interval", 1440)) if day else 1440
    learn.client, learn.cfg = client, cfg
    sim = sim_costs(cfg, mcfg, trading)

    def get_bars(sym):
        return market.bars(sym, mode, interval=iv) if iv != 1440 else market.bars(sym, mode)

    def make_ind(df, price=None):
        """Indicators for one coin. Day trading uses short candles with the live price patched into the newest one."""
        if day:
            df = df.copy()
            if price:
                df.iloc[-1, df.columns.get_loc("close")] = price
                df.iloc[-1, df.columns.get_loc("high")] = max(float(df["high"].iloc[-1]), price)
                df.iloc[-1, df.columns.get_loc("low")] = min(float(df["low"].iloc[-1]), price)
            return data.day_features(df, data.indicators(df), iv)
        return data.indicators(df)
    led = Ledger(mode, trading)
    added = led.sync_budget(float(cfg["live_budget_usd" if live else "paper_budget_usd"]))
    if added:
        tr = led.d.get("trend") or {}
        for k in ("start_equity", "peak"):         # added money is not profit
            if k in tr:
                tr[k] = round(tr[k] + added, 4)
        notify.send(f"{mode}: ${added:.2f} added to bot budget",
                    f"The {mode} account now has ${led.d['deposits']:.2f} to work with.")
    t = now()
    if mode != "crypto" and not broker.market_open():
        led.d["last_note"] = "Market closed, nothing to do."
        log_activity("scan", "US stock market is closed. Waiting for it to open.", mode=mode)
        led.save()
        return led

    bsym = mcfg.get("benchmark") or mcfg["watchlist"][0]
    prices = {s: market.price(s, mode) for s in set(list(led.d["positions"]) + [bsym])}
    b = led.d.get("bench")
    if not b or b.get("symbol") != bsym:
        b = led.d["bench"] = {"symbol": bsym, "start": prices[bsym], "last": prices[bsym]}
    b["last"] = prices[bsym]

    equity = led.equity(prices)
    today = t.date().isoformat()
    if led.d["day"] != today:
        led.d["day"], led.d["day_start_equity"], led.d["trades_today"] = today, equity, 0

    # 1) Hard-coded exits: stop-loss / take-profit. Checked every run, no AI involved.
    for sym, pos in list(led.d["positions"].items()):
        pos["high"] = max(pos.get("high") or pos["entry_price"], prices[sym])
        slow = pos.get("trend") and mcfg.get("engine") == "trend"            # trend positions are judged once a day, at the close
        why = "manual liquidate_now" if liquidate else None if slow else risk.exit_reason(pos, prices[sym], t)
        if why:
            sell(mode, trading, led, broker, sym, prices[sym], why, sim=sim)
    equity = led.equity(prices)
    led.d["last_equity"], led.d["last_prices"] = equity, prices

    trend_on = mode == "crypto" and mcfg.get("engine") == "trend"
    if liquidate:
        if trend_on:
            from . import trend_run
            trend_run.forget(led, broker, live)
        left = list(led.d["positions"])
        led.d["last_note"] = "liquidate_now is on: " + (f"still holding {', '.join(left)}, will retry." if left else "everything sold.")
        led.save()
        return led
    quant_on = day and mode == "crypto" and mcfg.get("engine", "quant") == "quant"
    if trend_on:                              # daily trend following: the main strategy
        from . import trend_run
        led.d["last_agent_run"] = iso(t)
        return trend_run.run(mode, cfg, trading, market, broker, led, mcfg, prices, equity, live, t, allow_new=allow_new)
    if not allow_new and not quant_on:
        led.d["last_note"] = "Paused: no new buys. Stop-loss and take-profit still active."
        led.save()
        return led

    # 2) Daily loss limit
    if not quant_on and risk.daily_loss_hit(cfg, equity, led.d["day_start_equity"]):
        led.d["last_note"] = "Daily loss limit hit. No new trades today."
        if led.d.get("loss_alert_day") != today:
            led.d["loss_alert_day"] = today
            notify.send(f"{mode}: daily loss limit hit", f"Equity ${equity:.2f}. No new trades until tomorrow (UTC).")
        led.save()
        return led

    # 2b) Day trading with the quant engine: scans every coin, scores opportunities, trades, explains.
    if quant_on:
        from . import quant_run
        led.d["last_agent_run"] = iso(t)
        return quant_run.run(mode, cfg, trading, market, broker, led, mcfg, prices, equity, sim, live, t, today, sell, allow_new=allow_new)

    # 3) Is it time for the committee to meet?
    last = led.d["last_agent_run"]
    if last and not os.environ.get("BOT_VOTE_EVERY_CHECK") and (t - parse(last)).total_seconds() < mcfg["check_every_hours"] * 3600 - 600:
        led.d["last_note"] = f"Waiting for next check (every {mcfg['check_every_hours']}h)."
        log_activity("scan", f"Price and stop-loss check done. The team votes again in a while (every {mcfg['check_every_hours']}h).", mode=mode)
        led.save()
        return led
    led.d["last_agent_run"] = iso(t)

    held = list(led.d["positions"])
    can_buy = len(held) < mcfg["max_open_positions"]
    # Scout: fresh ideas found by web research (only when there is room to buy).
    tips, scout_err = {}, ""
    if can_buy and (cfg.get("scout") or {}).get("enabled") and client is not None:
        try:
            ideas, scout_err = scout.refresh(client, cfg, mode, market, broker, avoid=held + mcfg["watchlist"])
            tips = {i["symbol"]: i for i in ideas}
            seen = led.d.setdefault("scout_logged", [])
            for sy, i in tips.items():
                if sy not in seen:
                    seen.append(sy)
                    del seen[:-40]
                    log_activity("scout", f"Scout found a new idea: {sy}. {str(i.get('thesis', ''))[:200]} Catalyst: {str(i.get('catalyst', ''))[:100]}", symbol=sy, mode=mode)
        except Exception as e:
            scout_err = f"{type(e).__name__}: {e}"
        if scout_err:
            log_activity("error", f"Scout could not search the web: {scout_err[:200]}", mode=mode)
        if scout_err and led.d.get("scout_alert_day") != today:
            led.d["scout_alert_day"] = today
            notify.send(f"{mode}: Scout could not search the web",
                        "The Scout (which looks for new trade ideas online) failed, so the bot is only watching your "
                        f"watchlist. Common cause: web search is not enabled for your Anthropic account, or the model "
                        f"does not support it. You can turn the Scout off in Settings.\nError: {scout_err}")
    extra = [s for s in tips if s not in held and s not in mcfg["watchlist"]]
    uni = []
    us_ = mcfg.get("universe_size")
    usize = (120 if us_ is None else int(us_)) if mode == "crypto" else 0      # older config files without the setting get 120
    if usize and can_buy:
        try:
            allowed = broker.tradable_symbols() if hasattr(broker, "tradable_symbols") else None
            uni = [s for s, _ in market.universe(usize, float(mcfg.get("universe_min_volume_usd", 150000)),
                                                 must_have=mcfg["watchlist"], allowed=allowed)]
            off = int(time.time() // 300) % max(1, len(uni))
            uni = uni[:len(mcfg["watchlist"])] + uni[off:] + uni[:off]      # rotate so a spending cap never starves the same coins
        except Exception as e:
            log_activity("error", f"Could not load the coin list from Kraken: {str(e)[:160]}. Using your watchlist only.", mode=mode)
    seen_s = set()
    base_list = [s for s in mcfg["watchlist"] + extra + uni if not (s in seen_s or seen_s.add(s))]
    to_eval = held + ([s for s in base_list if s not in held] if can_buy else [])
    macro = data.macro()
    decisions = []
    stats = {"calls": 0, "errors": 0, "first_error": ""}
    state = {"account_cash": broker.cash() if live else None}

    reg_cache = {}
    counters = {"scanned": 0, "capped": 0, "near": []}

    def throttle(key, hours):
        """True at most once per `hours` for this key (keeps the learning journals from filling with repeats)."""
        last = led.d.setdefault("rec_last", {})
        t0 = last.get(key)
        if t0 and (t - parse(t0)).total_seconds() < hours * 3600:
            return False
        last[key] = iso(t)
        if len(last) > 600:
            for kk in sorted(last, key=last.get)[:200]:
                del last[kk]
        return True

    def regime():
        if "r" not in reg_cache:
            try:
                r = make_ind(get_bars(bsym), prices.get(bsym))
                r["symbol"] = bsym
            except Exception as e:
                print(f"regime data unavailable: {e}")
                r = None
            reg_cache["r"] = r
        return reg_cache["r"]

    def consider(sym):
        nonlocal equity
        is_held = sym in led.d["positions"]
        df = get_bars(sym)
        price = prices.get(sym) or market.price(sym, mode)
        ind = make_ind(df, price)
        cache = {}

        def corr():
            """Highest 60-day return correlation between this symbol and anything else the bot holds."""
            best, who = None, None
            mine = df["close"].pct_change().dropna().tail(60)
            for other in led.d["positions"]:
                if other == sym:
                    continue
                theirs = get_bars(other)["close"].pct_change().dropna().tail(60)
                j = pd.concat([mine, theirs], axis=1, join="inner").dropna()
                if len(j) >= 20:
                    c = float(j.iloc[:, 0].corr(j.iloc[:, 1]))
                    if c == c and (best is None or c > best):
                        best, who = c, other
            return best, who

        s50, s200, lc_ = ind.get("sma50"), ind.get("sma200"), ind.get("last_close")
        weak = bool(lc_ and s50 and lc_ < s50 and (s200 is None or lc_ < s200))     # coin is in its own downtrend
        setup_ok, setup_txt = data.day_setup(ind) if day else (True, "")
        ctx = {"is_held": is_held, "ind": ind, "mcfg": mcfg, "costs": expected_costs(cfg, mcfg),
               "regime": regime, "corr": corr, "weak": weak and not day, "no_setup": day and not setup_ok}

        def build(role, votes):
            base = {"symbol": sym, "asset_class": mode, "already_holding": is_held}
            if day:
                base["trading_style"] = (f"DAY TRADING. Hold minutes to hours. Target +{mcfg['take_profit_pct']}%, stop -{mcfg['stop_loss_pct']}%, "
                                         f"trailing stop {mcfg.get('trail_pct', 0)}%, forced exit after {mcfg.get('max_hold_hours', 0)}h. Setup found: {setup_txt}")
            if role in ("technical", "quant"):
                return {**base, "indicators": ind}
            if role in ("fundamentals", "macro", "sentiment"):
                cache.setdefault("f", data.fundamentals(sym, mode))
            if role in ("research", "sentiment", "contrarian"):
                cache.setdefault("n", market.headlines(sym))
            if role in ("catalyst", "social", "forecaster"):
                cache.setdefault("r", research.gather(sym, mode))
            if role == "fundamentals":
                return {**base, "fundamentals": cache["f"], "macro": macro}
            if role == "macro":
                return {**base, "macro": macro, "market_regime": regime(),
                        "crypto_fear_greed": cache["f"].get("crypto_fear_greed")}
            if role == "research":
                return {**base, "headlines": cache["n"]}
            tip = ({"scout_tip": {"thesis": tips[sym]["thesis"], "catalyst": tips[sym]["catalyst"]}} if sym in tips else {})
            rd = cache.get("r", {}).get("data", {})
            if role == "catalyst":
                return {**base, **tip, "web_news": rd.get("web_news"), "sec_filings": rd.get("sec_filings"),
                        "next_earnings": rd.get("next_earnings"), "data_unavailable": list(cache["r"]["failed"])}
            if role == "social":
                return {**base, "reddit": rd.get("reddit"), "stocktwits": rd.get("stocktwits"),
                        "return_5d_pct": ind.get("return_5d_pct"), "rsi14": ind.get("rsi14"),
                        "data_unavailable": list(cache["r"]["failed"])}
            if role == "forecaster":
                keep = ("rsi14", "return_5d_pct", "return_20d_pct", "below_period_high_pct", "atr14_pct")
                return {**base, **tip, "indicators": {k: ind.get(k) for k in keep}, "macro": macro,
                        "web_news": rd.get("web_news"), "sec_filings": rd.get("sec_filings"),
                        "next_earnings": rd.get("next_earnings"), "reddit": rd.get("reddit"),
                        "stocktwits": rd.get("stocktwits"), "other_votes": votes,
                        "track_record": forecast.track_record(), "past_lessons": learn.recent_lessons(), "data_unavailable": list(cache["r"]["failed"])}
            if role == "sentiment":
                keep = ("rsi14", "return_5d_pct", "return_20d_pct", "below_period_high_pct")
                return {**base, "headlines": cache["n"], "macro": macro,
                        "crypto_fear_greed": cache["f"].get("crypto_fear_greed"),
                        "indicators": {k: ind.get(k) for k in keep}}
            if role == "contrarian":
                tip = ({"scout_tip": tips[sym]["thesis"]} if sym in tips else {})
                return {**base, **tip, "other_votes": votes, "indicators": ind, "headlines": cache["n"],
                        "past_lessons": learn.recent_lessons()}
            return {**base, "other_votes": votes, "indicators": ind, "past_lessons": learn.recent_lessons(),
                    "stop_loss_pct": mcfg["stop_loss_pct"], "take_profit_pct": mcfg["take_profit_pct"],
                    "max_position_pct": mcfg["max_position_pct"],
                    "portfolio": {"cash": round(led.d["cash"], 2), "equity": round(equity, 2),
                                  "open_positions": list(led.d["positions"])}}

        bud = cfg.get("ai_budget") or {}
        day_n = led.d.setdefault("ai_calls", {"day": today, "n": 0})
        if day_n["day"] != today:
            day_n.update(day=today, n=0)
        if not is_held and (stats["calls"] >= int(bud.get("calls_per_check", 25)) or day_n["n"] >= int(bud.get("calls_per_day", 2500))):
            counters["capped"] += 1
            return                      # spending cap reached for now: skip paid agents for new coins
        res = agents.panel(client, cfg, build, is_held, ctx)
        day_n["n"] += res["calls"]
        counters["scanned"] += 1
        near = is_held or res["buys"] >= res["need"] - 2
        if near and not is_held and throttle("v|" + sym, 3):
            learn.record_votes(mode, sym, price, res["votes"])
        fv = res["votes"].get("forecaster")
        if fv and throttle("f|" + sym, 3):
            forecast.record(mode, sym, price, fv)
        stats["calls"] += res["calls"]
        stats["errors"] += res["errors"]
        stats["first_error"] = stats["first_error"] or res["first_error"]
        interesting = near or sym in mcfg["watchlist"]
        if interesting:
            log_decision({"time": iso(), "trading": trading, "mode": mode, "symbol": sym, "held": is_held,
                          "buys": res["buys"], "need": res["need"], "sell_frac": res["sell_frac"], "votes": res["votes"]})
            decisions.append(f"{sym}: {res['buys']}/{res['need']} buy votes needed ({res['n']} agents)")
        no = [f"{AGENT_LABEL.get(k, k)}: {v['reason']}" for k, v in res["votes"].items() if v["vote"] != "buy"]
        if ctx["no_setup"]:
            no.insert(0, f"Setup: {setup_txt}")
        if near:
            counters["near"].append((sym, res["buys"], res["need"]))
        if interesting:
          log_activity("vote", f"{res['buys']} agents say buy (need {res['need']})" + (". ALL CLEAR, buying." if res["buy_ok"] else ". Held back by " + " | ".join(x[:90] for x in no[:2])),
                       symbol=sym, mode=mode, price=round(price, 6), buys=res["buys"], need=res["need"], held=is_held)

        if is_held and res["sell_frac"] >= cfg["sell_agreement_threshold"]:
            if risk.trade_limit_hit(cfg, led):
                return
            why = "agents voted to exit: " + "; ".join(
                v["reason"] for v in res["votes"].values() if v["vote"] == "sell")[:200]
            sell(mode, trading, led, broker, sym, price, why, agent_initiated=True, sim=sim)
        elif res["buy_ok"]:
            if risk.trade_limit_hit(cfg, led):
                decisions.append("(daily trade limit reached)")
                return
            usd, rej = risk.size_buy(cfg, mcfg, led, led.equity(prices), res["size_pct"], state["account_cash"])
            if not usd:
                decisions.append(f"{sym}: buy blocked ({rej})")
                print(f"{sym}: buy blocked: {rej}")
                return
            fill = broker.buy(sym, mode, usd)
            if not fill:
                notify.send(f"{mode}: BUY FAILED {sym}", "Order did not fill. Nothing was bought.")
                return
            px, qty = fill
            stop = px * (1 - mcfg["stop_loss_pct"] / 100)
            tp = px * (1 + mcfg["take_profit_pct"] / 100)
            cost = qty * px * (1 + sim[0])        # simulated slippage (paper only)
            qty = qty * (1 - sim[1])              # simulated fee, taken from the coins/shares received
            led.open(sym, qty, cost / qty, stop, tp, cost=cost)
            if day:
                led.d["positions"][sym].update({"trail_pct": mcfg.get("trail_pct"), "trail_arm_pct": mcfg.get("trail_arm_pct", 0),
                                                "max_hold_hours": mcfg.get("max_hold_hours"), "high": px})
            led.d["trades_today"] = led.d.get("trades_today", 0) + 1
            prices[sym] = px
            led.save()  # record immediately so a later crash cannot make the bot forget this buy
            why = "; ".join(f"{k}: {v['reason']}" for k, v in res["votes"].items())[:400]
            led.d["positions"][sym]["why"] = why
            led.save()
            log_trade({"time": iso(), "trading": trading, "mode": mode, "symbol": sym, "side": "buy",
                       "qty": qty, "price": px, "usd": round(cost, 2), "pnl_usd": "", "reason": why})
            log_activity("buy", f"BOUGHT {sym}: ${cost:.2f} at {px:,.4f}. Stop {stop:,.4f}, target {tp:,.4f}", symbol=sym, mode=mode)
            notify.send(f"{mode}: BOUGHT {sym} (${cost:.2f})",
                        f"Bought {qty:.6g} {sym} at {px:.2f}. Stop {stop:.2f}, target {tp:.2f}.\n\nAgents:\n" +
                        "\n".join(f"- {k} ({v['confidence']:.0f}%): {v['reason']}" for k, v in res["votes"].items()))
            equity = led.equity(prices)
            state["account_cash"] = broker.cash() if live else None

    try:
        forecast.resolve(lambda s, md: market.price(s, md))
        before = learn.benched()
        learn.resolve(lambda s, md: market.price(s, md))
        newly = learn.benched() - before
        if newly:
            notify.send(f"{mode}: agent benched", "The bot dropped " + ", ".join(sorted(newly)) +
                        " from the committee because its track record is clearly worse than chance. Details are in the "
                        "dashboard (AI Team tab); you can reinstate it there.")
    except Exception as e:
        print(f"scoring skipped: {e}")
    for sym in to_eval:
        if sym not in led.d["positions"] and (
                len(led.d["positions"]) >= mcfg["max_open_positions"] or risk.trade_limit_hit(cfg, led)):
            continue  # no room for a new buy: skip the AI calls and their cost
        try:
            consider(sym)
        except Exception as e:
            print(f"{sym}: skipped, {type(e).__name__}: {e}")
            decisions.append(f"{sym}: skipped ({type(e).__name__})")
            led.save()

    # If every AI call failed (bad key, no credit, outage) tell the person once a day.
    if stats["calls"] and stats["errors"] == stats["calls"] and led.d.get("agent_alert_day") != today:
        led.d["agent_alert_day"] = today
        notify.send(f"{mode}: AI agents are failing",
                    "Every agent call failed, so the bot cannot trade. Usual causes: Anthropic key wrong, "
                    f"out of credit, or spend limit reached.\nFirst error: {stats['first_error']}")

    led.d["last_equity"] = led.equity(prices)
    led.d["last_note"] = ("Checked: " + ", ".join(decisions)) if decisions else "Checked, nothing to evaluate."
    held_txt = ", ".join(f"{s} ({p['qty']:.6g})" for s, p in led.d["positions"].items()) or "nothing"
    near_txt = ", ".join(f"{s} {b}/{n}" for s, b, n in sorted(counters["near"], key=lambda x: -x[1])[:5]) or "none"
    log_activity("scan", f"Scanned {counters['scanned']} of {len(to_eval)} coins. Closest to a buy: {near_txt}. Holding {held_txt}. Equity ${led.d['last_equity']:.2f}."
                 + (f" (Paid-agent spending cap reached: skipped {counters['capped']} coins this check.)" if counters["capped"] else ""),
                 mode=mode, equity=round(led.d["last_equity"], 2), scanned=counters["scanned"], total=len(to_eval))
    led.save()
    return led


def _report_error(mode, trading, e):
    led = Ledger(mode, trading)
    msg = f"{type(e).__name__}: {e}"[:300]
    last = led.d.get("last_error_time")
    stale = (not last) or (now() - parse(last)).total_seconds() > 6 * 3600
    if led.d.get("last_error") != msg or stale:
        notify.send(f"{mode}: error", msg)
        led.d["last_error"], led.d["last_error_time"] = msg, iso()
    led.d["last_note"] = "Error on last run: " + msg
    led.save()
    return led


def main():
    if os.environ.get("BOT_ACTION") == "selftest" or "--selftest" in sys.argv:
        from . import selftest
        sys.exit(selftest.run())

    try:
        cfg = settings.load()
    except ValueError as e:
        write_heartbeat(ok=False, problem=str(e))
        notify.send("Config problem, bot did not run", str(e))
        sys.exit("CONFIG PROBLEM: " + str(e))
    errs = settings.validate(cfg)
    if errs:
        msg = "\n".join("- " + e for e in errs)
        write_heartbeat(ok=False, problem=msg)
        notify.send("Config problem, bot did not run", msg)
        sys.exit("CONFIG PROBLEM:\n" + msg)

    trading = cfg["trading"]
    modes = settings.active_modes(cfg)
    liquidate = bool(cfg.get("liquidate_now"))
    paused = bool(cfg.get("paused")) or liquidate
    ledgers = {m: Ledger(m, trading) for m in modes}

    # Paused with nothing open: nothing to protect, so do nothing (no keys needed).
    if paused and not any(l.d["positions"] for l in ledgers.values()) and not (cfg.get("paused") and "crypto" in modes):
        print("Paused in config.json and nothing is held. Doing nothing.")
        report.write_status(cfg, trading, ledgers)
        write_heartbeat(ok=True, trading=trading, mode=cfg.get("mode"), paused=True, errors=[])
        return

    use_kraken = settings.uses_kraken(cfg)
    kkey, ksecret = settings.kraken_keys()
    if (use_kraken and not (kkey and ksecret)) or (not paused and not os.environ.get("ANTHROPIC_API_KEY")):
        sys.exit("Missing secrets: need ANTHROPIC_API_KEY" + (" and KRAKEN_API_KEY and KRAKEN_API_SECRET" if use_kraken else "") +
                 " in Settings > Secrets. Run the selftest action to see exactly what is missing.")
    market = data.Market()
    if use_kraken:
        from .kraken import KrakenBroker
        kc = cfg.get("kraken") or {}
        broker = KrakenBroker(kkey, ksecret, market, quote=kc.get("quote", "CAD"), pair_overrides=kc.get("pairs") or {})
    else:
        from .broker import PaperBroker
        broker = PaperBroker(market)
    client = None
    if os.environ.get("ANTHROPIC_API_KEY"):
        import anthropic
        client = anthropic.Anthropic(max_retries=3, timeout=60.0)

    errors = []
    for m in modes:
        try:
            ledgers[m] = run_mode(m, cfg, trading, market, broker, client,
                                  allow_new=not paused, liquidate=liquidate)
        except Exception as e:
            print("ERROR in", m, e)
            errors.append(f"{m}: {type(e).__name__}: {e}"[:200])
            ledgers[m] = _report_error(m, trading, e)
        log_equity(m, trading, ledgers[m])
    try:
        report.write_status(cfg, trading, ledgers)           # a report, so a problem here must never hide that the check worked
    except Exception as e:
        errors.append(f"status page: {type(e).__name__}: {e}"[:200])
    write_heartbeat(ok=not errors, trading=trading, mode=cfg.get("mode"), paused=paused,
                    liquidating=liquidate, errors=errors)

    # Weekly summary, Sundays
    t = now()
    meta = settings.ROOT / "state" / f"meta_{trading}.json"
    wk = f"{t.isocalendar()[0]}-W{t.isocalendar()[1]}"
    last = json.loads(meta.read_text()).get("last_summary") if meta.exists() else None
    if t.weekday() == 6 and last != wk:
        notify.send(f"Weekly summary ({trading})", report.summary_text(trading, ledgers))
        meta.write_text(json.dumps({"last_summary": wk}))


if __name__ == "__main__":
    main()
