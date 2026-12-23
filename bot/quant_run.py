"""One check of the trading engine: read the market, grade old ideas, manage orders, look for new setups, explain everything.

Shadow book: EVERY setup from every strategy is followed to its real outcome with no money, using the same code as the lab.
Practice/real account: only trades a strategy version that has earned it, either in the lab (years of history, final test
passed) or forward in the shadow book. Until one does, the account waits and the shadow book keeps testing.
"""
import json
import math
import time
from datetime import timedelta

import numpy as np
import pandas as pd

from . import arena, data, exits as X, notify, quant, strategies as S
from .ledger import iso, log_activity, log_trade
from .settings import ROOT

STATE = ROOT / "state"
RISK = {"risk_pct": 0.25, "max_risk_pct": 0.50, "max_open_risk_pct": 1.0, "daily_loss_pct": 1.5, "weekly_loss_pct": 4.0, "max_drawdown_pct": 6.0,
        "max_correlation": 0.85, "max_spread_pct": 0.35, "max_positions": 4}
RISK_LIMITS = {"risk_pct": (0.05, 2), "max_risk_pct": (0.05, 3), "max_open_risk_pct": (0.1, 6), "daily_loss_pct": (0.5, 10), "weekly_loss_pct": (1, 20),
               "max_drawdown_pct": (2, 50), "max_correlation": (0.1, 1), "max_spread_pct": (0.02, 2), "max_positions": (1, 10)}
# Active practice: practice money only. Also trades strategies that have NOT proven themselves, in small amounts.
ACTIVE = {"min_daily_volume_usd": 50000}
COOLDOWN_H = 6                # after a stop-loss: no re-buying that coin for this long, and only on a setup that appeared afterwards
REVIEW_AFTER = 3              # losing trades in a row before a strategy is rested for REST_H hours
REST_H = 12
# evidence needed for a strategy to be promoted on shadow results alone, and for real money
FORWARD = {"n": 80, "blocks": 30}
LIVE = {"n": 500, "days": 30}
STAGES = ["coins_watched", "market_updates", "setups_found", "rejected_data", "rejected_strategy", "rejected_ml", "rejected_costs", "rejected_risk",
          "rejected_exchange", "orders_submitted", "orders_filled", "orders_expired", "orders_rejected"]


def _load(name, default):
    try:
        return json.loads((STATE / name).read_text())
    except Exception:
        return default


def _save(name, obj):
    STATE.mkdir(exist_ok=True)
    tmp = STATE / (name + ".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":"), default=str))
    tmp.replace(STATE / name)


# ------------------------------------------------------------------ evidence
def cell_stats(c):
    """Average result with an honest error bar: trades in the same 3 hours count as one piece of evidence."""
    n = c["n"]
    if not n:
        return {"n": 0, "blocks": 0}
    b = np.array(list(c["blocks"].values()), float)            # [sum, count] per 3-hour block
    mean = c["sum"] / n
    k = len(b)
    se = math.sqrt(((b[:, 0] - mean * b[:, 1]) ** 2).sum() * k / max(k - 1, 1)) / n if k > 1 else None
    return {"n": n, "blocks": k, "net_pct": round(mean, 3), "gross_pct": round(c["gross"] / n, 3), "win": round(c["w"] / n, 3), "se": round(se, 3) if se else None,
            "pf": round(c["pos"] / c["neg"], 2) if c["neg"] else None, "low": round(mean - 1.65 * se, 3) if se else None, "high": round(mean + 1.65 * se, 3) if se else None,
            "days": round((c["t1"] - c["t0"]) / 86400, 1)}


def add_result(stats, key, regime, t, r):
    c = stats["cells"].setdefault(key, {"n": 0, "w": 0, "sum": 0.0, "gross": 0.0, "pos": 0.0, "neg": 0.0, "blocks": {}, "reg": {}, "t0": t, "t1": t})
    x = r["net"]
    c["n"] += 1
    c["w"] += int(x > 0)
    c["sum"] += x
    c["gross"] += r["gross"]
    c["pos" if x > 0 else "neg"] += abs(x)
    c["t0"], c["t1"] = min(c["t0"], t), max(c["t1"], t)
    b = c["blocks"].setdefault(str(int(t // 10800)), [0.0, 0])
    b[0] = round(b[0] + x, 4)
    b[1] += 1
    g = c["reg"].setdefault(regime, [0, 0.0])
    g[0] += 1
    g[1] = round(g[1] + x, 4)


def status_of(key, stats, lab):
    """(status, expected net % per trade, reason). Status: approved | testing | suspended."""
    fw = cell_stats(stats["cells"].get(key) or {"n": 0})
    ok = lab.get("approved", {}).get(key) if not lab.get("synthetic") else None
    if ok:
        if fw["n"] >= 40 and fw["blocks"] >= 12 and (fw["high"] or 0) < 0:
            return "suspended", fw["net_pct"], "passed the lab but is losing on live data"
        exp = (60 * ok["net_pct"] * 0.5 + fw["n"] * fw.get("net_pct", 0)) / (60 + fw["n"])      # lab results are halved: real life is usually worse
        return "approved", round(exp, 3), "passed the lab's final test"
    if fw["n"] >= FORWARD["n"] and fw["blocks"] >= FORWARD["blocks"]:
        if fw["low"] > 0:
            return "approved", round(fw["net_pct"] - fw["se"], 3), "proved itself in the shadow book"
        if fw["high"] < 0:
            return "suspended", fw["net_pct"], "losing in the shadow book"
    return "testing", fw.get("net_pct"), "not proven yet"


def live_ready(key, stats):
    fw = cell_stats(stats["cells"].get(key) or {"n": 0})
    return fw["n"] >= LIVE["n"] and fw["days"] >= LIVE["days"] and (fw["low"] or -1) > 0


# ------------------------------------------------------------------ following shadow trades
def follow(p, df):
    """('wait' | 'unfilled' | 'lost' | 'done', result). Runs the lab's own simulator on the live candles."""
    i = int(df.index.searchsorted(pd.Timestamp(p["bar"], unit="s", tz="UTC")))
    if i >= len(df) or int(df.index[i].timestamp()) != p["bar"]:
        return ("lost" if i == 0 else "wait"), None
    a = [df[k].to_numpy(float) for k in ("open", "high", "low", "close")]
    if p["entry"] == "maker" and len(df) - 1 - i >= 3 and not (a[2][i + 1:i + 4] < a[3][i] * 0.9998).any():
        return "unfilled", None
    r = S.simulate(*a, i, p["atr"], p["params"], p["cost"], p["entry"])
    return ("done", r) if r else ("wait", None)


def closed(df, minutes, now_ts):
    """Only finished candles."""
    return df.iloc[:-1] if df.index[-1].timestamp() + minutes * 60 > now_ts else df


def ml_probability(model, f, name):
    x = {c: float(f[c].iloc[-1]) if c in f and f[c].iloc[-1] == f[c].iloc[-1] else 0.0 for c in model["cols"]}
    if "is_" + name in x:
        x["is_" + name] = 1.0
    p = np.clip(model["model"].predict_proba(pd.DataFrame([x])[model["cols"]])[0, 1], 1e-4, 1 - 1e-4)
    p = float(model["cal"].predict_proba([[math.log(p / (1 - p))]])[0, 1])
    if not 0 <= p <= 1:
        raise ValueError("invalid prediction")
    return p


def size(equity, cash, stop_pct, cost_pct, rk, min_order, max_pos_pct):
    """RiskBudget / (stop distance + costs). Returns (usd, reason)."""
    loss = (stop_pct + cost_pct) / 100
    usd = min(equity * rk["risk_pct"] / 100 / loss, equity * max_pos_pct / 100, cash * 0.98)
    if usd < min_order:
        if min_order <= min(equity * max_pos_pct / 100, cash * 0.98) and min_order * loss <= equity * rk["max_risk_pct"] / 100:
            return min_order, ""
        return 0.0, f"the ${min_order:g} minimum order would risk ${min_order * loss:.2f}, over the {rk['max_risk_pct']:g}% limit"
    return math.floor(usd * 100) / 100, ""


# ------------------------------------------------------------------ the check
def run(mode, cfg, trading, market, broker, led, mcfg, prices, equity, sim, live, t, today, sell_fn, allow_new=True):
    t_start = time.perf_counter()
    now_ts = t.timestamp()
    rk = {**RISK, **(mcfg.get("risk") or {})}
    act = bool(mcfg.get("active_practice")) and trading == "paper" and not live
    if act:
        rk.update({**ACTIVE, **(mcfg.get("active") or {})})
    stats = _load("shadow_stats.json", {"cells": {}, "recent": [], "since": now_ts})
    pend = _load("shadow_pending.json", [])
    marks = _load("shadow_marks.json", {})
    fun_all = _load("funnel.json", {})
    fun = fun_all.setdefault(today, {k: 0 for k in STAGES})
    lab = _load("lab_report.json", {})
    errors, timing = [], {}
    fee_info, fee_block = led.d.get("fee_info") or {}, ""
    if live:
        if now_ts - fee_info.get("t", 0) > 6 * 3600:
            try:
                fee_info = led.d["fee_info"] = {"t": now_ts, **broker.fee_info(list(dict.fromkeys(mcfg["watchlist"] + list(led.d["positions"]))))}
            except Exception as e:
                errors.append(f"could not read your Kraken fees: {str(e)[:80]}")
        if now_ts - fee_info.get("t", 0) > 24 * 3600:
            fee_block = "Kraken's current fees could not be confirmed"
        elif fee_info:
            mcfg = dict(mcfg, maker_fee_pct=fee_info["maker"], taker_fee_pct=fee_info["taker"])
    model = None
    if (lab.get("ml") or {}).get("approved"):
        try:
            import joblib
            model = joblib.load(STATE / "ml_model.joblib")
        except Exception as e:
            errors.append(f"machine-learning model could not be loaded, continuing without it: {type(e).__name__}")

    # ---- coins and candles
    bsym = mcfg.get("benchmark") or mcfg["watchlist"][0]
    try:
        allowed = broker.tradable_symbols() if hasattr(broker, "tradable_symbols") else None
        uni = [s for s, _ in market.universe(int(mcfg.get("universe_size", 120) or 0), float(mcfg.get("universe_min_volume_usd", 150000)), must_have=mcfg["watchlist"], allowed=allowed)] if int(mcfg.get("universe_size", 120) or 0) else []
    except Exception as e:
        uni = []
        errors.append(f"coin list: {str(e)[:120]}")
    syms = list(dict.fromkeys(list(led.d["positions"]) + [bsym] + mcfg["watchlist"] + uni))
    frames, bad = {}, []
    t0 = time.perf_counter()
    for s in syms:
        try:
            d = market.bars(s, mode, interval=15)
            if now_ts - d.index[-1].timestamp() > 15 * 60 * 3.2:
                bad.append(s)
                continue
            frames[(s, "15m")] = closed(d, 15, now_ts)
        except Exception as e:
            bad.append(s)
            if len(errors) < 6:
                errors.append(f"{s}: {str(e)[:100]}")
    timing["load_candles_ms"] = (time.perf_counter() - t0) * 1000
    good = [s for s in syms if (s, "15m") in frames]
    halt = ""
    if len(syms) >= 6 and len(bad) / len(syms) > 0.5:
        halt = f"market data is unreliable ({len(bad)} of {len(syms)} coins stale or failing)"
    elif bsym not in good:
        halt = f"no fresh data for {bsym}"
    fun["coins_watched"] = max(fun["coins_watched"], len(good))
    live_h = (getattr(market, "live", None) or {}).get("health") or {}
    micro = (getattr(market, "live", None) or {}).get("micro") or {}

    slow = [45]                 # longer candles are fetched a few coins at a time after a start, so a check never takes many minutes

    def bars(s, tf):
        if (s, tf) not in frames:
            m = S.TIMEFRAMES[tf]
            kw = {} if s == bsym or not getattr(market, "can_budget", False) else {"budget": slow}
            frames[(s, tf)] = closed(market.bars(s, mode, interval=m, **kw), m, now_ts)
        return frames[(s, tf)]

    # ---- finish shadow trades whose outcome is now known
    still, research = [], []
    for p in pend:
        try:
            st, r = follow(p, bars(p["sym"], p["tf"]))
        except Exception:
            st, r = ("lost" if now_ts - p["bar"] > 8 * 86400 else "wait"), None
        if st == "wait" and now_ts - p["bar"] < (p["params"]["bars"] + 12) * S.TIMEFRAMES[p["tf"]] * 60:
            still.append(p)
            continue
        if st == "done":
            add_result(stats, p["key"], p["regime"], p["bar"], r)
            stats["recent"] = (stats["recent"] + [{"t": p["bar"], "sym": p["sym"], "key": p["key"], "regime": p["regime"], "net": round(r["net"], 3), "why": r["why"], "taken": p.get("taken", False), "no": p.get("no", "")[:90]}])[-300:]
        if st in ("done", "unfilled"):
            research.append({k: p.get(k) for k in ("bar", "sym", "key", "regime", "taken", "no", "ev", "ml", "v")} | ({"st": st} if not r else {"st": r["why"], "in": r["entry"], "out": r["exit"], "net": round(r["net"], 3), "mfe": round(r["mfe"], 2), "mae": round(r["mae"], 2)}))
    pend = still
    # ---- resting orders
    cost_model = lambda s: S.costs(mcfg, spread_of(s) / 2)

    def spread_of(s):
        q = market.quote(s) if hasattr(market, "quote") and s in getattr(market, "_ba", {}) else None
        return (q[1] - q[0]) / ((q[0] + q[1]) / 2) * 100 if q else 0.12
    orders = led.d.setdefault("orders", {})
    for s in list(orders):
        o = orders[s]
        try:
            _manage_order(s, o, orders, led, broker, market, mode, trading, live, mcfg, now_ts, fun, halt, allow_new)
        except Exception as e:
            errors.append(f"order {s}: {type(e).__name__}: {str(e)[:80]}")

    # ---- trailing stops (identical rule to the lab; hard stops, targets and time limits were already checked by main)
    for s, pos in led.d["positions"].items():
        if pos.get("params") and s in good:
            since = frames[(s, "15m")]
            hi = since[since.index > pd.Timestamp(pos["opened"])]["high"].max()
            pos["high"] = max(pos.get("high") or pos["entry_price"], prices.get(s, 0), hi if hi == hi else 0)
            pos["low"] = min(pos.get("low") or pos["entry_price"], prices.get(s) or pos["entry_price"])
            new = S.trail_stop(pos["stop"], pos["high"], pos["atr"], pos["params"])
            if new > pos["stop"] * 1.0005:
                pos["stop"] = new
                log_activity("scan", f"{s}: stop raised to {new:,.6g}", symbol=s, mode=mode)

    # ---- profit targets: a waiting sell order at the target pays the lower fee. It only counts when the price trades through it.
    for s, pos in list(led.d["positions"].items()):
        if pos.get("maker_tp") and s in good and not live:
            m = frames[(s, "15m")]
            fresh = m[m.index >= pd.Timestamp(pos["opened"]).ceil("15min")]["high"].max()
            if max(fresh if fresh == fresh else 0, prices.get(s, 0)) > pos["maker_tp"] * 1.0002:
                _sold_at_target(s, pos, led, mode, trading, mcfg, now_ts)
    _learn_from_exits(led, now_ts, mode)

    # ---- account limits
    for s in led.d["positions"]:
        prices.setdefault(s, market.price(s, mode))
    equity = led.equity(prices)
    wk = "%d-W%02d" % t.isocalendar()[:2]
    if led.d.get("risk_epoch") != S.VERSION:                # new engine, new practice period: measure drawdown from here
        led.d.update(risk_epoch=S.VERSION, peak_equity=equity, epoch_start=iso(t), epoch_equity=equity, week=wk, week_start_equity=equity, last_trade_ts=now_ts)
    mark = str(mcfg.get("reset_daily_loss") or "")
    if mark and trading == "paper" and led.d.get("daily_reset") != mark:      # practice only, once per request: today's loss limit counts from here
        led.d["daily_reset"], led.d["day_start_equity"] = mark, equity
        log_activity("scan", f"Today's loss limit was reset at your request. It now counts from ${equity:.2f}.", mode=mode)
    if led.d.get("week") != wk:
        led.d["week"], led.d["week_start_equity"] = wk, equity
    peak = led.d["peak_equity"] = max(led.d.get("peak_equity") or equity, equity)
    dd = (1 - equity / peak) * 100 if peak else 0.0
    block = ""
    limits = not (act and (mcfg.get("active") or {}).get("loss_limits") is False)      # can only be off for practice money: act is never true on a real account
    if not allow_new:
        block = "new buys are paused in your settings"
    elif halt or fee_block:
        block = halt or fee_block
    elif limits and equity <= led.d["day_start_equity"] * (1 - rk["daily_loss_pct"] / 100):
        block = f"daily loss limit ({rk['daily_loss_pct']:g}%) reached"
    elif limits and equity <= led.d["week_start_equity"] * (1 - rk["weekly_loss_pct"] / 100):
        block = f"weekly loss limit ({rk['weekly_loss_pct']:g}%) reached"
    elif limits and dd >= rk["max_drawdown_pct"]:
        block = f"account is {dd:.1f}% below its peak (limit {rk['max_drawdown_pct']:g}%)"
    if block and allow_new and led.d.get("block_alert") != today + block[:12]:
        led.d["block_alert"] = today + block[:12]
        notify.send(f"{mode}: no new buys", f"Reason: {block}. Open positions are still protected and the shadow book keeps testing.")

    # ---- new setups, once per finished candle
    race = arena.load()
    try:
        arena.settle(race, bars, now_ts)
    except Exception as e:
        errors.append(f"virtual portfolios: {type(e).__name__}: {str(e)[:80]}")
    rows, checked, sig_ms = [], 0, []
    regimes = marks.setdefault("regimes", {})
    btc_x = None
    for tf, m in S.TIMEFRAMES.items():
        bar_now = int(now_ts // (m * 60)) * m * 60 - m * 60             # start time of the newest finished candle
        todo = [s for s in good if marks.get(f"{s}|{tf}", 0) < bar_now]
        if not todo:
            continue
        try:
            btc = bars(bsym, tf)
        except Exception as e:
            errors.append(f"{bsym} {tf}: {str(e)[:80]}")
            continue
        for s in todo:
            try:
                d = bars(s, tf)
                last = int(d.index[-1].timestamp())
                if last <= marks.get(f"{s}|{tf}", 0):
                    continue
                q0 = time.perf_counter()
                sigs, reg, f = S.latest_signals(d, None if s == bsym else btc, tf)
                sig_ms.append((time.perf_counter() - q0) * 1000)
            except data.NotLoaded:
                continue
            except Exception as e:
                if len(errors) < 8:
                    errors.append(f"{s} {tf}: {type(e).__name__}: {str(e)[:80]}")
                continue
            marks[f"{s}|{tf}"] = last
            checked += 1
            fun["market_updates"] += 1
            if tf == "1h":
                regimes[s] = reg
            if last < bar_now - m * 60:
                continue                                                 # an old gap, not a fresh signal
            c = cost_model(s)
            if tf == "15m":
                sigs += _older(s, d, f, reg, btc, micro.get(s), cfg, mcfg)
            for g in sigs:
                fun["setups_found"] += 1
                entry = (lab.get("approved", {}).get(g["key"]) or {}).get("entry", "maker")
                g.update(sym=s, cost=c, entry=entry, rt=S.round_trip(c, entry))
                stage, why = _judge(g, f, spread_of(s), stats, lab, model, rk, live, micro.get(s), act)
                rows.append((g, stage, why))
                if not g["key"].startswith("old_") and stage != "rejected_data" and not why.startswith("barely moves"):
                    arena.offer(race, g, micro.get(s))
    timing["signal_ms_p50"], timing["signal_ms_p95"], timing["signal_ms_p99"] = (round(float(np.percentile(sig_ms, q)), 2) if sig_ms else None for q in (50, 95, 99))

    if sig_ms:
        marks["sig_timing"] = {k: timing[k] for k in ("signal_ms_p50", "signal_ms_p95", "signal_ms_p99")}
    timing.update(marks.get("sig_timing") or {})

    # ---- decide: best expected return first
    acted = []
    rows.sort(key=lambda r: -(r[0].get("ev") if r[0].get("ev") is not None else -99))
    for g, stage, why in rows:
        q0 = time.perf_counter()
        s = g["sym"]
        if not stage:
            held = set(led.d["positions"]) | set(orders)
            open_risk = sum(max(0.0, p["entry_price"] - p["stop"]) * p["qty"] for p in led.d["positions"].values()) + sum(o["usd"] * o["stop_pct"] / 100 for o in orders.values())
            stop_pct = g["params"]["stop"] * g["atr"] / g["close"] * 100
            usd, rej = size(equity, led.d["cash"] - sum(o["usd"] * 1.01 for o in orders.values()), stop_pct, g["rt"], rk,
                            float(mcfg.get("min_order_usd", 10)), float(mcfg.get("max_position_pct", 50)))
            rest = _resting(led, g, now_ts)
            twin = _twin(frames, s, held, rk["max_correlation"])
            if block:
                stage, why = "rejected_risk", block
            elif rest:
                stage, why = "rejected_risk", rest
            elif s in held:
                stage, why = "rejected_risk", "already holding or ordering this coin"
            elif len(held) >= rk["max_positions"]:
                stage, why = "rejected_risk", f"{rk['max_positions']} positions already open"
            elif twin:
                stage, why = "rejected_risk", twin
            elif not usd:
                stage, why = "rejected_exchange", rej
            elif open_risk + usd * (stop_pct + g["rt"]) / 100 > equity * rk["max_open_risk_pct"] / 100:
                stage, why = "rejected_risk", f"total open risk would pass {rk['max_open_risk_pct']:g}%"
            else:
                try:
                    if _enter(g, usd, stop_pct, led, orders, broker, market, mode, trading, live, mcfg, now_ts, fun):
                        acted.append(s)
                        g["taken"] = True
                    else:
                        stage, why = "orders_rejected", "the exchange did not accept the order"
                except Exception as e:
                    stage, why = "orders_rejected", f"order error: {type(e).__name__}: {str(e)[:80]}"
                    errors.append(f"{s}: {why}")
            timing["decision_to_order_ms"] = round((time.perf_counter() - q0) * 1000, 2)
        if stage:
            fun[stage] += 1
        g["stage"], g["no"] = stage or "taken", why or ""
        pend.append({"key": g["key"], "sym": s, "tf": g["tf"], "bar": g["bar"], "atr": g["atr"], "params": g["params"], "entry": g["entry"], "cost": g["cost"], "regime": g["regime"],
                     "taken": bool(g.get("taken")), "no": g["no"], "ev": g.get("ev"), "ml": g.get("ml"), "v": S.VERSION})
        if g.get("x"):
            research.append({"st": "seen", "bar": g["bar"], "sym": s, "key": g["key"], "stage": g["stage"], "x": g["x"]})
    pend = pend[-4000:]
    arena.save(race)
    if research:
        p_ = ROOT / "logs" / "research" / f"{today[:7]}.jsonl"
        p_.parent.mkdir(parents=True, exist_ok=True)
        with open(p_, "a") as fh:
            fh.writelines(json.dumps(r, separators=(",", ":"), default=str) + "\n" for r in research)


    # ---- explain
    recent = marks.setdefault("latest", [])
    recent[:0] = [{"t": now_ts, "sym": g["sym"], "strategy": g["strategy"], "tf": g["tf"], "regime": g["regime"], "ev": g.get("ev"), "status": g.get("status"), "ml": g.get("ml"), "cost_pct": round(g["rt"], 2),
                   "stop_pct": round(g["params"]["stop"] * g["atr"] / g["close"] * 100, 2), "stage": g["stage"], "no": g["no"]} for g, *_ in rows[:40]]
    del recent[60:]
    for k in sorted(fun_all)[:-21]:
        del fun_all[k]
    strat = []
    for key in _all_keys(stats):
        st, exp, why = status_of(key, stats, lab)
        strat.append({"key": key, "status": st, "expected": exp, "why": why, **cell_stats(stats["cells"].get(key) or {"n": 0})})
    strat.sort(key=lambda r: ({"approved": 0, "testing": 1, "suspended": 2}[r["status"]], -(r.get("net_pct") if r.get("net_pct") is not None else -99)))
    idle_h = (now_ts - (led.d.get("last_trade_ts") or now_ts)) / 3600
    ap = [r["key"] for r in strat if r["status"] == "approved"]
    timing["whole_check_ms"] = round((time.perf_counter() - t_start) * 1000)
    timing["load_candles_ms"] = round(timing["load_candles_ms"])
    out = {"v": 2, "time": iso(t), "mode": mode, "regime": regimes.get(bsym, "unknown"), "regime_counts": _count(regimes.get(s) for s in good if s in regimes), "coins": len(good), "bad": len(bad), "block": block, "active": act, "loss_limits": limits, "arena": arena.table(race), "arena_recent": race["recent"][-10:][::-1], "money": _money(led, mcfg, now_ts, fee_info), "positions": _explain(led, prices, mcfg, stats, now_ts), "resting": _rest_list(led, now_ts),
           "drawdown_pct": round(dd, 2), "epoch": {"start": led.d.get("epoch_start"), "equity": led.d.get("epoch_equity")}, "risk": rk, "fees": S.fees(mcfg), "funnel": fun, "funnel_days": fun_all, "latest": recent, "strategies": strat, "open_shadow": len(pend),
           "shadow": _shadow_summary(stats, now_ts), "idle": _idle(idle_h, ap, block, fun, fun_all, lab, stats) if idle_h >= 4 else None, "orders": {s: {k: o[k] for k in ("limit", "usd", "key", "exp")} for s, o in orders.items()},
           "timing": timing, "feed": live_h.get("connected", False), "errors": errors[:8]}
    _save("quant_scan.json", out)
    _save("shadow_stats.json", stats)
    _save("shadow_pending.json", pend)
    _save("shadow_marks.json", marks)
    _save("funnel.json", fun_all)
    if checked:
        log_activity("scan", f"Checked {checked} finished candles on {len(good)} coins. Market: {out['regime'].replace('_', ' ')}. {len(rows)} setups found, {len(acted)} ordered. {len(pend)} shadow trades running. Equity ${equity:.2f}."
                     + (f" No new buys: {block}." if block else "" if ap else " Active practice is on: trading unproven strategies in small amounts." if act else " No strategy has proven itself yet, so the account is waiting."), mode=mode, equity=round(equity, 2), scanned=len(good), total=len(syms))
    for g, *_ in rows[:3]:
        if not g.get("taken"):
            log_activity("vote", f"{g['strategy'].replace('_', ' ')} setup on the {g['tf']} chart. Shadow trade only: {g['no'][:180]}", symbol=g["sym"], mode=mode, buys=0, need=1, held=False, price=g["close"])
    for e in errors[:3]:
        log_activity("error", e[:200], mode=mode)
    led.d["last_equity"], led.d["last_prices"] = led.equity(prices), prices
    led.d["last_note"] = (f"No new buys: {block}." if block else f"Watching {len(good)} coins. " + (f"Trading: {', '.join(ap)}." if ap else "Active practice: trading unproven strategies in small amounts." if act else "No strategy has proven itself yet; testing in the shadow book."))
    led.save()
    return led


def _judge(g, f, spread, stats, lab, model, rk, live, mic, act=False):
    """Everything that can stop a setup before account risk is considered. Returns (stage, reason); ('', '') means go."""
    st, exp, why = status_of(g["key"], stats, lab)
    g["status"], g["ev"] = st, exp
    g["x"] = {k: round(float(f[k].iloc[-1]), 3) for k in S.ML_FEATURES if f[k].iloc[-1] == f[k].iloc[-1]} if not g["key"].startswith("old_") else None
    if spread > rk["max_spread_pct"]:
        return "rejected_data", f"spread is {spread:.2f}% (limit {rk['max_spread_pct']}%): too thin to trade"
    dv = float(f["dollar_vol"].iloc[-1]) * (1440 / S.TIMEFRAMES[g["tf"]])
    if dv < rk.get("min_daily_volume_usd", 250000):
        return "rejected_data", f"only ${dv:,.0f} traded a day: too thin to trade"
    sp = g["params"]["stop"] * g["atr"] / g["close"] * 100 if "params" in g and g.get("close") else 99
    if sp < 0.6:
        return "rejected_costs", f"barely moves (normal swing {sp:.2f}%), so fees would eat any gain"
    if g["regime"] == "shock":
        return "rejected_data", "abnormal price spike"
    if act and st == "testing" and not live and not g["key"].startswith("old_"):
        g["ev"] = _guess(g["key"], stats, lab)
        g["explore"] = True
        if g["ev"] < -2:
            return "rejected_strategy", f"did badly on history ({g['ev']:+.2f}% per trade), so it is not worth practising"
        return "", ""
    if st != "approved":
        return "rejected_strategy", why
    if live and not live_ready(g["key"], stats):
        return "rejected_strategy", f"real money needs {LIVE['n']} shadow trades over {LIVE['days']} days first"
    by = (lab.get("approved", {}).get(g["key"]) or {}).get("by_regime", {}).get(g["regime"])
    if by and by["trades"] >= 30 and by["net_pct"] < 0:
        return "rejected_strategy", f"loses money in a {g['regime'].replace('_', ' ')} market"
    if model:
        try:
            g["ml"] = round(ml_probability(model, f, g["strategy"]), 3)
        except Exception as e:
            return "rejected_ml", f"model returned an invalid prediction ({type(e).__name__})"
        if g["ml"] < model["cut"]:
            return "rejected_ml", f"model gives {g['ml'] * 100:.0f}%, needs {model['cut'] * 100:.0f}%"
    extra = max(0.0, g["rt"] - (lab.get("costs_pct") or {}).get("round_trip_maker_entry", g["rt"]))      # this coin is dearer than the lab assumed
    g["ev"] = round((exp or 0) - extra, 3)
    if g["ev"] <= 0.05:
        return "rejected_costs", f"expected {g['ev']:+.2f}% after costs, needs more than +0.05%"
    return "", ""


def _guess(key, stats, lab):
    """Honest expectation for an unproven strategy: its history result, moved toward its live shadow result as that grows."""
    h = next((t["net_pct"] for t in lab.get("all_trials", []) if t["key"] == key and t["entry"] == "maker" and t["trades"] >= 100 and t["net_pct"] is not None), -1.5)
    fw = cell_stats(stats["cells"].get(key) or {"n": 0})
    return round((100 * h + fw["n"] * (fw.get("net_pct") or 0)) / (100 + fw["n"]), 3)


def _older(s, d, f, reg, btc, mic, cfg, mcfg):
    """The 12 strategies from the previous version, still followed in the shadow book for comparison."""
    x = {"f15": quant.feats(d.tail(300)), "price": float(d["close"].iloc[-1]), "f1h": None, "f5": None, "btc": quant.feats(btc.tail(300)), "regime": "range" if reg in ("range", "compression") else "bull_trend",
         "book": {"imbalance": (1 + mic["imbalance_10"]) / max(1e-6, 1 - mic["imbalance_10"]), "spread_pct": mic["spread_pct"]} if mic else None}
    out, a = [], float(f["atr"].iloc[-1])
    for name, fn in quant.FUNCS.items():
        try:
            g = fn(x)
        except Exception:
            g = None
        if g and a > 0:
            _, k, rr, hrs = quant.STRATEGIES[name]
            out.append({"key": f"old_{name}|15m|0", "strategy": "old " + name, "tf": "15m", "variant": 0, "params": {"stop": k, "rr": rr, "trail": None, "bars": int(hrs * 4)}, "regime": reg, "atr": a,
                        "close": x["price"], "bar": int(d.index[-1].timestamp())})
    return out


def _enter(g, usd, stop_pct, led, orders, broker, market, mode, trading, live, mcfg, now_ts, fun):
    s = g["sym"]
    fun["orders_submitted"] += 1
    keep = {k: g[k] for k in ("key", "strategy", "tf", "regime", "params", "atr", "ev")} | {"explore": bool(g.get("explore"))}
    if g["entry"] == "maker":
        dip = mcfg.get("buy_dips", True)
        life = (6 if dip else 3) * S.TIMEFRAMES[g["tf"]] * 60
        q = market.quote(s) if hasattr(market, "quote") else None
        want = g["close"] - 0.5 * g["atr"] if dip else g["close"]          # history study: waiting for half a normal swing lost the least
        lim = min(want, q[0]) if q else want                  # never above the best bid, so it rests instead of crossing
        txid = None
        if live:
            txid = broker.place_limit(s, usd, lim, life)
            if not txid:
                return False
        orders[s] = {**keep, "limit": lim, "usd": usd, "stop_pct": stop_pct, "t": now_ts, "exp": now_ts + life, "txid": txid}
        led.save()
        log_activity("scan", f"ORDER: buy {s} at {lim:,.6g} (${usd:.2f}), {g['strategy'].replace('_', ' ')} on the {g['tf']} chart. Waits up to {life / 3600:g}h to fill.", symbol=s, mode=mode)
        return True
    r = broker.buy(s, mode, usd)
    if not r:
        return False
    px, qty = r
    if not live:
        eff = px * (1 + float(mcfg["slip_pct"] if "slip_pct" in mcfg else S.DEFAULT_SLIP_PCT) / 100) * (1 + S.fees(mcfg)[1] / 100)
        px, qty = eff, usd / eff
    _opened(s, keep, px, qty, led, mode, trading, now_ts, fun, "market order", ref=px if live else r[0])
    return True


def _opened(s, o, eff, qty, led, mode, trading, now_ts, fun, how, ref):
    """Book a filled buy. eff = price including fees (what we really paid), ref = the fill price stops are measured from."""
    p = o["params"]
    stop, target = S.plan(ref, o["atr"], p)
    led.open(s, qty, eff, stop, target, cost=qty * eff)
    why = f"{o['strategy'].replace('_', ' ')} on the {o['tf']} chart, {o['regime'].replace('_', ' ')} market ({how})" + ("; practice trade, strategy not proven" if o.get("explore") else "")
    if target and mcfg_tp(led):
        led.d["positions"][s].update(take_profit=None, maker_tp=target)
    _fee(led, now_ts, qty * eff - qty * ref, "maker" if "resting" in how else "taker", qty * ref)
    led.d["positions"][s].update(params=p, atr=o["atr"], high=ref, max_hold_hours=p["bars"] * S.TIMEFRAMES[o["tf"]] / 60, strategy=o["strategy"], key=o["key"], regime=o["regime"], why=why, ref=ref, explore=bool(o.get("explore")))
    led.d["trades_today"] = led.d.get("trades_today", 0) + 1
    led.d["last_trade_ts"] = now_ts
    led.save()
    fun["orders_filled"] += 1
    log_trade({"time": iso(), "trading": trading, "mode": mode, "symbol": s, "side": "buy", "qty": qty, "price": ref, "usd": round(qty * eff, 2), "pnl_usd": "", "reason": why})
    txt = f"Stop {stop:,.6g}, " + (f"target {target:,.6g}" if target else "trailing exit, no fixed target") + f", expected {o['ev']:+.2f}% after costs."
    log_activity("buy", f"BOUGHT {s} (${qty * eff:.2f}): {why}. {txt}", symbol=s, mode=mode)
    notify.send(f"{mode}: BOUGHT {s} (${qty * eff:.2f})", f"{why}\n{txt}")


def _manage_order(s, o, orders, led, broker, market, mode, trading, live, mcfg, now_ts, fun, halt, allow_new):
    """Has it filled, expired, or should it be pulled? An order is never assumed filled."""
    over = now_ts >= o["exp"] or bool(halt) or not allow_new
    if live:
        st, eff, qty = broker.limit_status(s, o["txid"])
        if st == "open" and over:
            broker.cancel(o["txid"])
            st, eff, qty = broker.limit_status(s, o["txid"])               # it may have filled while we were cancelling
        if st == "open":
            return
        orders.pop(s)
        if qty > 0:
            _opened(s, o, eff, qty, led, mode, trading, now_ts, fun, "resting order", ref=o["limit"])
        else:
            fun["orders_expired"] += 1
        led.save()
        return
    m1 = market.bars(s, mode, interval=1)
    m1 = m1[(m1.index >= pd.Timestamp(o["t"], unit="s", tz="UTC").ceil("min")) & (m1.index < pd.Timestamp(o["exp"], unit="s", tz="UTC"))]
    if len(m1) and float(m1["low"].min()) < o["limit"] * 0.9998:            # same trade-through rule as the lab
        orders.pop(s)
        eff = o["limit"] * (1 + S.fees(mcfg)[0] / 100)
        _opened(s, o, eff, o["usd"] / eff, led, mode, trading, now_ts, fun, "resting order", ref=o["limit"])
    elif over:
        orders.pop(s)
        fun["orders_expired"] += 1
        led.save()
        log_activity("scan", f"{s}: buy order at {o['limit']:,.6g} cancelled, the price never came to it.", symbol=s, mode=mode)


def _twin(frames, s, held, limit):
    a = frames.get((s, "15m"))
    for h in held:
        b = frames.get((h, "15m"))
        if a is None or b is None or h == s:
            continue
        j = pd.concat([a["close"].pct_change().tail(96), b["close"].pct_change().tail(96)], axis=1, join="inner").dropna()
        if len(j) > 30 and j.corr().iloc[0, 1] > limit:
            return f"moves almost exactly like {h}, which is already open"
    return ""


def _all_keys(stats):
    return list(dict.fromkeys([f"{n}|{tf}|{k}" for n, sp in S.STRATEGIES.items() for tf in S.TIMEFRAMES for k in range(len(sp["params"]))] + list(stats["cells"])))


def _count(xs):
    out = {}
    for x in xs:
        out[x] = out.get(x, 0) + 1
    return out


def _shadow_summary(stats, now_ts):
    r = [x for x in stats["recent"] if x["t"] > now_ts - 86400]
    miss = sorted((x for x in r if x["net"] > 0 and not x["taken"]), key=lambda x: -x["net"])[:5]
    return {"last_24h": len(r), "wins": sum(x["net"] > 0 for x in r), "avg_net_pct": round(sum(x["net"] for x in r) / len(r), 3) if r else None, "total": sum(c["n"] for c in stats["cells"].values()), "best_missed": miss, "newest": stats["recent"][-12:][::-1]}


def _idle(h, approved, block, fun, days, lab, stats):
    past = [d["setups_found"] for k, d in sorted(days.items())[:-1]][-7:]
    out = [f"The bot is working: it checked {fun['market_updates']} candles and found {fun['setups_found']} setups today" + (f" (usual day: {sum(past) / len(past):.0f})." if past else ".")]
    if block:
        out.append(f"New buys are blocked: {block}.")
    if not lab:
        out.append("The strategies have not been tested on history yet. Press Run backtest below, or wait: it starts by itself.")
    elif not approved:
        out.append("No strategy has shown a profit after Kraken's fees, in the lab or the shadow book. Not trading is currently the better result.")
    else:
        top = sorted(((k, v) for k, v in fun.items() if k.startswith("rejected_") and v), key=lambda x: -x[1])[:2]
        out.append("Main reasons setups were skipped: " + ", ".join(f"{k[9:]} ({v})" for k, v in top) + ".")
    c = [cell_stats(x) for x in stats["cells"].values()]
    n = sum(x["n"] for x in c)
    if n >= 50:
        out.append(f"If it had taken all {n} shadow trades, the average would be {sum(x['net_pct'] * x['n'] for x in c if x['n']) / n:+.2f}% each after costs.")
    return {"hours": round(h, 1), "findings": out}


# ------------------------------------------------------------------ money, fees and lessons
def mcfg_tp(led):
    return led.d.get("trading") == "paper"                      # real accounts sell at the target instantly until Kraken orders are proven there


def _fee(led, now_ts, usd, kind, traded):
    """Fees really charged, per day."""
    d = led.d.setdefault("fee_days", {}).setdefault(time.strftime("%Y-%m-%d", time.gmtime(now_ts)), {"maker": 0.0, "taker": 0.0, "maker_usd": 0.0, "taker_usd": 0.0})
    d[kind] = round(d[kind] + max(0.0, usd), 5)
    d[kind + "_usd"] = round(d[kind + "_usd"] + traded, 2)


def _sold_at_target(s, pos, led, mode, trading, mcfg, now_ts):
    px, mk = pos["maker_tp"], S.fees(mcfg)[0] / 100
    qty, net = pos["qty"], px * (1 - mk)
    pnl = led.close(s, net)
    _fee(led, now_ts, qty * px * mk, "maker", qty * px)
    led.d["last_trade_ts"] = now_ts
    led.d.setdefault("exits", []).append({"t": now_ts, "sym": s, "strategy": pos.get("strategy"), "pnl": round(pnl, 4), "why": "target"})
    led.save()
    log_trade({"time": iso(), "trading": trading, "mode": mode, "symbol": s, "side": "sell", "qty": qty, "price": px, "usd": round(qty * net, 2), "pnl_usd": round(pnl, 2), "reason": "take-profit (waiting order, lower fee)"})
    log_activity("sell", f"SOLD {s} at its target {px:,.6g} with a waiting order ({pnl:+.2f} USD after fees)", symbol=s, mode=mode)
    notify.send(f"{mode}: SOLD {s} ({pnl:+.2f})", f"Reached its target of {px:,.6g}. Profit/loss {pnl:+.2f} USD after fees.")


def _learn_from_exits(led, now_ts, mode):
    """Turn finished trades into cooldowns: per coin after a loss, per strategy after several losses in a row."""
    ex = led.d.setdefault("exits", [])
    for e in ex:
        if e.get("seen"):
            continue
        e["seen"] = True
        if e["pnl"] < 0:
            led.d.setdefault("cool", {})[e["sym"]] = {"until": e["t"] + COOLDOWN_H * 3600, "after": e["t"]}
        run = led.d.setdefault("loss_run", {})
        k = e.get("strategy") or "?"
        run[k] = 0 if e["pnl"] >= 0 else run.get(k, 0) + 1
        if run[k] >= REVIEW_AFTER:
            led.d.setdefault("rest", {})[k] = now_ts + REST_H * 3600
            run[k] = 0
            log_activity("scan", f"{k.replace('_', ' ')} lost {REVIEW_AFTER} times in a row, so it rests for {REST_H} hours. Its shadow trades continue.", mode=mode)
    led.d["exits"] = ex[-60:]


def _resting(led, g, now_ts):
    c = (led.d.get("cool") or {}).get(g["sym"])
    if c and (now_ts < c["until"] or g["bar"] <= c["after"]):
        return f"lost on this coin {max(0, now_ts - c['after']) / 3600:.1f}h ago: waiting {COOLDOWN_H}h and for a new setup"
    u = (led.d.get("rest") or {}).get(g["strategy"], 0)
    return f"{g['strategy'].replace('_', ' ')} is resting after {REVIEW_AFTER} losses in a row" if now_ts < u else ""


def _rest_list(led, now_ts):
    return {"coins": {k: round((v["until"] - now_ts) / 3600, 1) for k, v in (led.d.get("cool") or {}).items() if v["until"] > now_ts}, "strategies": {k: round((v - now_ts) / 3600, 1) for k, v in (led.d.get("rest") or {}).items() if v > now_ts}}


def _money(led, mcfg, now_ts, info):
    days = led.d.get("fee_days") or {}
    def total(n):
        cut = time.strftime("%Y-%m-%d", time.gmtime(now_ts - n * 86400))
        return round(sum(d["maker"] + d["taker"] for k, d in days.items() if k > cut), 3)
    mk, tk = (sum(d[k] for d in days.values()) for k in ("maker_usd", "taker_usd"))
    f = S.fees(mcfg)
    return {"maker": f[0], "taker": f[1], "source": "your Kraken account" if info else "Kraken's published entry tier", "volume_30d": info.get("volume"), "to_next_tier": info.get("to_next"), "fees_today": total(1), "fees_week": total(7), "fees_month": total(30), "fees_all": total(99999),
            "maker_share": round(mk / (mk + tk) * 100) if mk + tk else None, "since": min(days) if days else None}


def _explain(led, prices, mcfg, stats, now_ts):
    """Each open trade in plain numbers: what it takes to truly break even, and what stop and target mean after fees."""
    mk, tk = S.fees(mcfg)
    out = []
    for s, p in led.d["positions"].items():
        paid = p["entry_price"]                                    # already includes the buying fee
        px = prices.get(s, paid)
        sell = tk + S.DEFAULT_SLIP_PCT
        net = lambda x, fee=sell: round((x * (1 - fee / 100) / paid - 1) * 100, 2)
        t = p.get("maker_tp") or p.get("take_profit")
        fw = cell_stats(stats["cells"].get(p.get("key")) or {"n": 0})
        out.append({"sym": s, "bought": p.get("ref", paid), "now": px, "break_even": round(paid / (1 - sell / 100), 10), "gross_pct": round((px / p.get("ref", paid) - 1) * 100, 2), "net_pct": net(px), "best_pct": round((max(p.get("high") or 0, px) / p.get("ref", paid) - 1) * 100, 2), "worst_pct": round((min(p.get("low") or px, px) / p.get("ref", paid) - 1) * 100, 2),
                    "stop": p["stop"], "net_at_stop": net(p["stop"]), "target": t, "net_at_target": net(t, mk if p.get("maker_tp") else sell) if t else None, "win_chance": round(fw["win"] * 100) if fw["n"] >= 20 else None, "win_from": fw["n"], "why": p.get("why", ""), "hours": round((now_ts - pd.Timestamp(p["opened"]).timestamp()) / 3600, 1), "hours_left": round((p.get("max_hold_hours") or 0) - (now_ts - pd.Timestamp(p["opened"]).timestamp()) / 3600, 1),
                    "keep": "Holding: neither the stop, the target nor the time limit has been reached." + (" The stop has moved up to protect gains." if p.get("ref") and p["stop"] > p["ref"] else "")})
    return out
