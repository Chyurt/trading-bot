"""One check of the quant day-trading engine: scan -> classify -> score -> decide -> trade -> record -> explain."""
import json
import time
from datetime import timezone

import pandas as pd

from . import notify, quant, risk
from .ledger import iso, log_activity, log_trade, parse

STATE = quant.STATE


def _patch(df, price, iv_min):
    """Put the live price into the newest (still forming) candle so signals see what is happening right now."""
    df = df.copy()
    if price:
        df.iloc[-1, df.columns.get_loc("close")] = price
        df.iloc[-1, df.columns.get_loc("high")] = max(float(df["high"].iloc[-1]), price)
        df.iloc[-1, df.columns.get_loc("low")] = min(float(df["low"].iloc[-1]), price)
    return df


def _stale(df, iv_min, now_ts):
    last = df.index[-1].timestamp()
    return now_ts - last > iv_min * 60 * 3.2


def run(mode, cfg, trading, market, broker, led, mcfg, prices, equity, sim, live, t, today, sell_fn, allow_new=True):
    qc = quant.qcfg(mcfg)
    prof = quant.PROFILES.get(qc["profile"], quant.PROFILES["balanced"])
    now_ts = t.timestamp()
    stats = quant.load_stats()
    pending = quant._load("quant_pending.json", [])
    errors = []
    bsym = mcfg.get("benchmark") or mcfg["watchlist"][0]
    held = list(led.d["positions"])
    can_buy = allow_new and len(held) < mcfg["max_open_positions"]

    # ---- universe
    uni = []
    usize = int(mcfg.get("universe_size", 120) or 0)
    if usize:
        try:
            allowed = broker.tradable_symbols() if hasattr(broker, "tradable_symbols") else None
            uni = [s for s, _ in market.universe(usize, float(mcfg.get("universe_min_volume_usd", 150000)), must_have=mcfg["watchlist"], allowed=allowed)]
        except Exception as e:
            errors.append(f"coin list: {str(e)[:120]}")
            log_activity("error", f"Could not load the coin list from Kraken: {str(e)[:160]}. Using your watchlist only.", mode=mode)
    seen = set()
    syms = [s for s in held + [bsym] + mcfg["watchlist"] + uni if not (s in seen or seen.add(s))]

    # ---- data (15-minute candles for everything, cached; stale feeds are skipped, never traded)
    f15, frames, stale, failed = {}, {}, [], []
    for s in syms:
        try:
            df = market.bars(s, mode, interval=15)
            px = prices.get(s) or market.price(s, mode)
            if _stale(df, 15, now_ts):
                stale.append(s)
                continue
            df = _patch(df, px, 15)
            frames[s] = df
            f15[s] = quant.feats(df)
            prices.setdefault(s, px)
        except Exception as e:
            failed.append(s)
            if len(errors) < 6:
                errors.append(f"{s}: {type(e).__name__}: {str(e)[:100]}")
    total = len(syms)
    halted = ""
    if total and (len(stale) + len(failed)) / total > qc["stale_halt_frac"] and total >= 6:
        halted = f"market data unreliable ({len(stale)} stale, {len(failed)} failed of {total}); new trades halted"
    if bsym not in f15:
        halted = halted or f"benchmark {bsym} has no fresh data; new trades halted"

    # ---- market regime from the benchmark
    mreg = {"regime": "abnormal", "why": "no data"}
    btc = f15.get(bsym)
    btc1h = None
    if btc is not None:
        try:
            btc1h = quant.feats(market.bars(bsym, mode, interval=60))
        except Exception:
            btc1h = None
        mreg = quant.classify(btc, btc1h)
    mkt_ret_4h = (float(btc["c"].iloc[-1]) / float(btc["c"].iloc[-17]) - 1) * 100 if btc is not None and len(btc["c"]) > 17 else 0.0

    # ---- score previously recorded candidates against what really happened
    def get_df(sym):
        return frames[sym] if sym in frames else market.bars(sym, mode, interval=15)
    pending, n_done = quant.resolve(stats, pending, get_df, now_ts)
    quant.select_champions(stats, iso(t))

    # ---- manage open positions (beyond the fixed stop/target already checked)
    cost_rt = quant.costs_pct(cfg, mcfg)
    min_order = float(mcfg.get("min_order_usd", cfg.get("min_order_usd", 10)))
    for sym in list(led.d["positions"]):
        pos = led.d["positions"][sym]
        if sym not in f15 or not pos.get("strategy"):
            continue
        try:
            for act in quant.manage(pos, prices[sym], f15[sym], t, min_order, cost_rt):
                if act[0] == "stop":
                    pos["stop"] = act[1]
                    log_activity("scan", f"{sym}: trailing stop raised to {act[1]:,.6g} (locking in profit)", symbol=sym, mode=mode)
                elif act[0] == "partial" and sym in led.d["positions"]:
                    _partial(mode, trading, led, broker, sym, prices[sym], act[1], act[2], sim)
                    pos["stop"] = max(pos["stop"], pos["entry_price"] * (1 + cost_rt / 100))
                    pos["partial_done"] = True
                elif act[0] == "sell" and sym in led.d["positions"]:
                    if sell_fn(mode, trading, led, broker, sym, prices[sym], act[1], sim=sim):
                        led.d["last_trade_ts"] = now_ts
                    break
        except Exception as e:
            errors.append(f"manage {sym}: {type(e).__name__}: {str(e)[:100]}")
    held = list(led.d["positions"])
    can_buy = allow_new and len(held) < mcfg["max_open_positions"] and not halted

    # ---- drawdown guard
    equity = led.equity(prices)
    peak = led.d["peak_equity"] = max(led.d.get("peak_equity", 0.0), equity)
    dd = (1 - equity / peak) * 100 if peak > 0 else 0.0
    dd_limit = float(qc["max_drawdown_pct"])
    if dd >= dd_limit:
        can_buy = False
        if led.d.get("dd_alert_day") != today:
            led.d["dd_alert_day"] = today
            notify.send(f"{mode}: drawdown limit reached", f"Account is {dd:.1f}% below its peak (limit {dd_limit:g}%). New buys are stopped until you raise the limit or add money.")

    # ---- stage 1: score every coin on 15-minute data
    scan = {"total": total, "scanned": 0, "stale": len(stale) + len(failed), "signals": 0, "passed": 0, "reasons": {}, "total_cost_blocked": 0,
            "market_regime": mreg["regime"], "market_regime_why": mreg.get("why", "")}
    cands = {}     # sym -> (all signals, ranked)
    regimes = {}
    ranks = {}
    for s in f15:
        ranks[s] = quant.rank_score(f15[s])
    book_of, extra = {}, {}

    def build_x(s, with_extra):
        x = {"f15": f15[s], "price": prices[s], "f1h": extra.get(s, {}).get("f1h"), "f5": extra.get(s, {}).get("f5"),
             "btc": btc, "book": book_of.get(s), "regime": regimes[s]["regime"]}
        return x

    for s in f15:
        try:
            regimes[s] = quant.classify(f15[s], extra.get(s, {}).get("f1h"))
        except Exception:
            regimes[s] = {"regime": "abnormal", "why": "classification failed"}
    if can_buy:
        order = sorted(f15, key=lambda s: -ranks[s])
        for s in f15:
            if s in held:
                continue
            allsig, ranked = quant.evaluate(s, build_x(s, False), stats, cfg, mcfg, qc)
            cands[s] = (allsig, ranked)
        # ---- stage 2: the most promising coins get 5-minute and 1-hour candles plus the order book
        want = [s for s in order if s not in held][:qc["finalists"]]
        for s, (allsig, ranked) in cands.items():
            if ranked and s not in want:
                want.append(s)
        want = want[:qc["finalists"] + 3]
        for s in want:
            try:
                extra[s] = {"f1h": quant.feats(market.bars(s, mode, interval=60)), "f5": quant.feats(market.bars(s, mode, interval=5))}
            except Exception as e:
                errors.append(f"{s} extra timeframes: {str(e)[:80]}")
            try:
                book_of[s] = market.depth(s)
            except Exception:
                pass
            try:
                regimes[s] = quant.classify(f15[s], extra.get(s, {}).get("f1h"))
                cands[s] = quant.evaluate(s, build_x(s, True), stats, cfg, mcfg, qc)
            except Exception as e:
                errors.append(f"{s} evaluate: {str(e)[:80]}")

    # ---- decisions
    rows, passing = [], []
    for s, (allsig, ranked) in cands.items():
        scan["scanned"] += 1
        for sg in allsig:
            scan["signals"] += 1
        if not ranked:
            continue
        primary = ranked[0]
        take, why, dist = quant.decide(primary, prof, live)
        if mreg["regime"] == "abnormal" or regimes[s]["regime"] == "abnormal":
            take, why = False, why + [f"abnormal/unstable market ({regimes[s].get('why', mreg.get('why', ''))})"]
        if mkt_ret_4h <= -3.0 and s != bsym:
            take, why = False, why + [f"market is dumping ({bsym} {mkt_ret_4h:+.1f}% in 4h)"]
        for r in why:
            k = r.split(" below ")[0].split(" is ")[0][:60]
            scan["reasons"][k] = scan["reasons"].get(k, 0) + 1
            if "trading cost" in r:
                scan["total_cost_blocked"] += 1
        row = {"symbol": s, "strategy": primary["strategy"], "regime": primary["regime"], "quality": primary.get("quality_total", primary["quality"]),
               "p": primary["p"], "p_n": primary["p_n"], "calibrated": primary["calibrated"], "ev_net_pct": primary["ev_net_pct"],
               "stop_pct": primary["stop_pct"], "target_pct": primary["target_pct"], "cost_pct": primary["cost_pct"], "status": primary["status"],
               "confluence": primary.get("confluence", []), "reasons": primary["reasons"], "take": take, "why_not": why, "distance": dist,
               "signals": [x["strategy"] for x in allsig]}
        rows.append(row)
        for sg in allsig:
            ok_s, why_s, _ = quant.decide(sg, prof, live)
            quant.record(pending, s, sg, taken=False, why_not=why_s or ["passed"], now_ts=now_ts, qc=qc)
        if take:
            scan["passed"] += 1
            passing.append((primary, row))

    # ---- execute
    bought = []
    passing.sort(key=lambda pr: -pr[0]["ev_net_pct"])
    for sg, row in passing:
        if len(led.d["positions"]) >= mcfg["max_open_positions"] or risk.trade_limit_hit(cfg, led):
            row["why_not"] = ["no free position slot or daily trade limit reached"]
            row["take"] = False
            continue
        sym = sg["symbol"]
        # correlated exposure
        corr = _max_corr(frames, sym, list(led.d["positions"]))
        if corr is not None and corr[0] > qc["corr_limit"]:
            row["why_not"], row["take"] = [f"moves {corr[0]:.2f} like {corr[1]}, which you already hold"], False
            continue
        # 1-minute timing check: do not buy into a candle-by-candle drop
        try:
            m1 = market.bars(sym, mode, interval=1).tail(5)
            if len(m1) >= 4 and float(m1["close"].iloc[-1]) < float(m1["close"].iloc[-4]) * 0.996:
                row["why_not"], row["take"] = ["1-minute chart is still falling fast: waiting for it to steady"], False
                continue
        except Exception:
            pass
        px_now = prices[sym]
        usd, rej = quant.size_usd(equity, led.d["cash"] if not live else min(led.d["cash"], broker.cash() or led.d["cash"]), sg, prof, mcfg, min_order, sg["status"])
        if not usd:
            row["why_not"], row["take"] = [rej], False
            continue
        fill = broker.buy(sym, mode, usd)
        if not fill:
            notify.send(f"{mode}: BUY FAILED {sym}", "Order did not fill. Nothing was bought.")
            errors.append(f"buy {sym}: order did not fill")
            continue
        px, qty = fill
        stop = sg["stop"] * px / sg["price"]
        tp = sg["target"] * px / sg["price"]
        cost = qty * px * (1 + sim[0])
        qty = qty * (1 - sim[1])
        led.open(sym, qty, cost / qty, stop, tp, cost=cost)
        led.d["positions"][sym].update({"strategy": sg["strategy"], "regime": sg["regime"], "variant": sg["variant"], "risk": px - stop,
                                        "invalid_below": sg.get("invalid_below"), "horizon_h": sg["horizon_h"], "high": px,
                                        "max_hold_hours": sg["horizon_h"] * 2, "p": sg["p"], "ev": sg["ev_net_pct"],
                                        "why": f"{sg['strategy']} in {sg['regime']} market: " + "; ".join(sg["reasons"])})
        led.d["trades_today"] = led.d.get("trades_today", 0) + 1
        led.d["last_trade_ts"] = now_ts
        prices[sym] = px
        led.save()
        log_trade({"time": iso(), "trading": trading, "mode": mode, "symbol": sym, "side": "buy", "qty": qty, "price": px,
                   "usd": round(cost, 2), "pnl_usd": "", "reason": led.d["positions"][sym]["why"][:400]})
        log_activity("buy", f"BOUGHT {sym} (${cost:.2f}) with the {sg['strategy']} strategy: {'; '.join(sg['reasons'])}. "
                            f"Win chance {sg['p'] * 100:.0f}%, expected net {sg['ev_net_pct']:+.2f}%, stop {stop:,.6g}, target {tp:,.6g}.", symbol=sym, mode=mode)
        notify.send(f"{mode}: BOUGHT {sym} (${cost:.2f})",
                    f"{sg['strategy']} setup in a {sg['regime']} market.\n" + "\n".join("- " + r for r in sg["reasons"]) +
                    f"\nWin chance {sg['p'] * 100:.0f}%, expected net {sg['ev_net_pct']:+.2f}% after costs.\nStop {stop:.6g}, target {tp:.6g}.")
        row["bought"] = True
        bought.append(sym)
        equity = led.equity(prices)

    # mark the ones actually bought in the journal (every candidate was recorded above, taken or not)
    for p in pending:
        if p["t"] == now_ts and p["sym"] in bought and p["strategy"] == led.d["positions"].get(p["sym"], {}).get("strategy"):
            p["taken"], p["why_not"] = True, []

    # ---- explain: write the live picture
    rows.sort(key=lambda r: (not r.get("bought"), not r["take"], -r["ev_net_pct"]))
    last_trade = led.d.get("last_trade_ts") or led.d.setdefault("quant_started", now_ts)
    diag = quant.diagnose(scan, stats, last_trade, now_ts, qc, qc["profile"])
    if diag["triggered"] and led.d.get("idle_alert_day") != today and not bought and can_buy:
        led.d["idle_alert_day"] = today
        notify.send(f"{mode}: no trades for {diag['idle_hours']}h - here is why", "\n".join("- " + x for x in diag["findings"]))
    strat_rows = []
    for name in quant.STRATEGIES:
        ch = stats["champion"].get(name, "base")
        status, sm = quant.validation_status(stats, name, ch, qc, live)
        strat_rows.append({"strategy": name, "family": quant.STRATEGIES[name][0], "variant": ch, "status": status, **sm})
    out = {"time": iso(t), "mode": mode, "profile": qc["profile"], "market": {"symbol": bsym, "regime": mreg["regime"], "why": mreg.get("why", ""),
                                                                              "ret_4h_pct": round(mkt_ret_4h, 2)},
           "halted": halted, "drawdown_pct": round(dd, 2), "scan": scan, "candidates": rows[:30], "strategies": strat_rows,
           "diagnostic": diag, "missed_avoided": quant.missed_and_avoided(stats, 1.0, now_ts), "resolved_now": n_done,
           "pending": len(pending), "events": stats["events"][-8:], "errors": errors[:8],
           "regime_counts": _count([r["regime"] for r in regimes.values()])}
    quant._save("quant_scan.json", out)
    quant._save("quant_stats.json", stats)
    quant._save("quant_pending.json", pending)

    top = rows[0] if rows else None
    near = "; ".join(f"{r['symbol']} {r['strategy']} (EV {r['ev_net_pct']:+.2f}%)" for r in rows[:3]) or "none"
    log_activity("scan", f"Scanned {scan['scanned']} of {total} coins ({scan['stale']} stale). Market: {mreg['regime']}. {scan['signals']} setups found, "
                         f"{scan['passed']} passed. Best: {near}. Holding {', '.join(led.d['positions']) or 'nothing'}. Equity ${equity:.2f}."
                         + (f" HALTED: {halted}" if halted else ""), mode=mode, equity=round(equity, 2), scanned=scan["scanned"], total=total)
    for r in rows[:3]:
        if r["take"] or r.get("bought"):
            continue
        log_activity("vote", f"{r['strategy']} on {r['symbol']}: quality {r['quality']:.2f}, win chance {r['p'] * 100:.0f}%, expected {r['ev_net_pct']:+.2f}% net. "
                             f"Skipped: {'; '.join(r['why_not'][:2])[:200]}", symbol=r["symbol"], mode=mode, buys=0, need=1, held=False)
    if diag["triggered"] and not bought:
        log_activity("scan", "Idle check: " + " ".join(diag["findings"][:3])[:380], mode=mode)
    for e in errors[:3]:
        log_activity("error", e[:200], mode=mode)
    led.d["last_equity"] = led.equity(prices)
    led.d["last_prices"] = prices
    led.d["last_note"] = f"Quant scan: {scan['scanned']} coins, {scan['signals']} setups, {scan['passed']} passed. Market {mreg['regime']}." + (f" Bought {', '.join(bought)}." if bought else "")
    led.save()
    return led


def _count(xs):
    out = {}
    for x in xs:
        out[x] = out.get(x, 0) + 1
    return out


def _max_corr(frames, sym, others):
    if sym not in frames:
        return None
    mine = frames[sym]["close"].pct_change().dropna().tail(80)
    best = None
    for o in others:
        if o == sym or o not in frames:
            continue
        j = pd.concat([mine, frames[o]["close"].pct_change().dropna().tail(80)], axis=1, join="inner").dropna()
        if len(j) >= 30:
            c = float(j.iloc[:, 0].corr(j.iloc[:, 1]))
            if c == c and (best is None or c > best[0]):
                best = (c, o)
    return best


def _partial(mode, trading, led, broker, sym, price, frac, why, sim):
    pos = led.d["positions"][sym]
    qty = pos["qty"] * frac
    try:
        res = broker.sell(sym, qty)
    except Exception as e:
        notify.send(f"{mode}: PARTIAL SELL ERROR {sym}", f"{type(e).__name__}: {e}")
        return False
    if not res or res == "missing":
        return False
    fill, q = res
    net = fill * (1 - sim[0]) * (1 - sim[2])
    pnl = led.reduce(sym, q, net)
    led.save()
    log_trade({"time": iso(), "trading": trading, "mode": mode, "symbol": sym, "side": "sell", "qty": q, "price": fill,
               "usd": round(q * net, 2), "pnl_usd": round(pnl, 2), "reason": "partial: " + why})
    log_activity("sell", f"SOLD HALF of {sym} at {fill:,.6g}: {why} ({pnl:+.2f} USD)", symbol=sym, mode=mode)
    notify.send(f"{mode}: took profit on half of {sym} ({pnl:+.2f})", why)
    return True
