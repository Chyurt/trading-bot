"""Live side of the trend strategy (rules in trend.py). Once a day, after the daily candle closes at 00:00 UTC, it works out how much of each coin
to own and trades the difference. In between, every couple of minutes, it checks the
loss limit and the profit protection of each holding, looks after waiting orders and updates the dashboard."""
import json
import os
import time
from datetime import datetime, timedelta, timezone

import pandas as pd

from . import notify, strategies as S, trend as T
from .data import cache_file
from .ledger import iso, log_activity, log_trade
from .quant_run import _fee, _money
from .settings import ROOT

CFG = {"coins": T.DEFAULTS["coins"], "vol_target": T.DEFAULTS["vol_target"], "min_volume_usd": 1e6, "min_order_usd": 5.0}
WAIT_S = 3600                              # buy with a waiting order (lower fee) for an hour, then buy at once
LIVE_AFTER_DAYS, LIVE_MAX_DROP = 60, 25.0  # real money: only after 60 days of practice, and no new buys once 25% below the peak
# gold, wrapped and staked copies: not coins of their own (the study's price list has none either)
SKIP = {"PAXG", "XAUT", "WBTC", "TBTC", "CBBTC", "CBETH", "LSETH", "METH", "MSOL", "JITOSOL", "WETH", "STETH", "WSTETH"}
OUT = ROOT / "state" / "trend.json"


def forget(led, broker, live):
    """Cancel waiting orders and decide afresh next time."""
    for s, o in list((led.d.get("orders") or {}).items()):
        if live and o.get("txid"):
            broker.cancel(o["txid"])
        led.d["orders"].pop(s)
    st = led.d.setdefault("trend", {})
    st.pop("key", None)
    st["sell"] = {}


def _daily(market, s, mode, want_day):
    """Closed daily candles, making sure yesterday's is among them."""
    df = market.bars(s, mode, days=1100)
    if df.index[-1].date() < want_day:
        try:
            os.remove(cache_file(s, 1440))
        except OSError:
            pass
        df = market.bars(s, mode, days=1100)
    if df.index[-1].date() < want_day:
        raise RuntimeError(f"{s}: Kraken has not published yesterday's candle yet")
    return df[df.index.date <= want_day]


def decide(market, mode, held, tc, equity, day, allowed=None, blocked=None):
    """What to own, from closed daily candles only. Returns (coins, problems, Bitcoin's trend). blocked: coins sold by a stop, {coin: price}."""
    blocked = {} if blocked is None else blocked
    names = [s for s, _ in market.universe(30, tc["min_volume_usd"] / 5, allowed=allowed) if s.split("/")[0] not in SKIP][:max(15, 2 * int(tc["coins"]))]
    names += [s for s in ["BTC/USD", *held, *blocked] if s not in names]
    rows, errs = {}, []
    for s in names:
        try:
            df = _daily(market, s, mode, day)
            c = df["close"]
            m = T.models(c)
            v = T.volatility(c).iloc[-1]
            rows[s] = {"sym": s, "close": float(c.iloc[-1]), "models": m, "share": sum(x["in"] for x in m) / len(m), "vol": None if v != v else float(v), "traded": float((c * df["volume"]).tail(30).median())}
            if s == "BTC/USD":
                btc = {"close": float(c.iloc[-1]), "average": float(c.tail(T.BTC_DAYS).mean())}
            if s in blocked and T.may_return(rows[s]["share"], float(c.iloc[-1]), float(c.tail(20).max()), blocked[s]):
                blocked.pop(s)
        except Exception as e:
            errs.append(f"{s}: {e}"[:120])
            if s in held or s in ("BTC/USD", "ETH/USD"):
                raise RuntimeError(f"daily prices missing for {s}, will try again: {e}")
    if len(errs) > 3:
        raise RuntimeError("daily prices missing for several coins, will try again: " + errs[0])
    q = pd.DataFrame(rows).T
    liquid = pd.to_numeric(q["traded"])
    btc["up"] = btc["close"] > btc["average"]
    w = {} if not btc["up"] else T.targets(q["share"].astype(float), pd.to_numeric(q["vol"]), liquid[liquid >= tc["min_volume_usd"]], int(tc["coins"]), tc["vol_target"])
    pick = set(liquid[liquid >= tc["min_volume_usd"]].sort_values(ascending=False).index[:int(tc["coins"])])
    for s, r in rows.items():
        r["picked"], r["want"] = s in pick, round(0.0 if s in blocked else w.get(s, 0.0), 5)
    return rows, errs, btc


def run(mode, cfg, trading, market, broker, led, mcfg, prices, equity, live, t, allow_new=True):
    now_ts = t.timestamp()
    tc = {**CFG, **(mcfg.get("trend") or {})}
    st = led.d.setdefault("trend", {})
    st.setdefault("since", iso(t))
    st.setdefault("start_equity", round(equity, 4))
    st["peak"] = max(st.get("peak", 0), equity)
    orders = led.d.setdefault("orders", {})
    for s in [s for s, o in orders.items() if not o.get("trend")]:           # left over from day trading
        if live and orders[s].get("txid"):
            broker.cancel(orders[s]["txid"])
        orders.pop(s)
    day = t.date() - timedelta(days=1)
    key = f"v{T.VERSION}|{day}|{tc['coins']}|{tc['vol_target']}|{led.d['deposits']}"
    errs = []
    _protect(led, broker, market, mode, trading, live, mcfg, now_ts, st, prices)
    block = "" if allow_new else "paused"
    if live and not block:
        block = _live_block(st, equity, t)
    if st.get("key") != key or (st.get("skipped") and not block):
        try:
            allowed = broker.tradable_symbols() if hasattr(broker, "tradable_symbols") else None
            rows, errs, st["btc"] = decide(market, mode, list(led.d["positions"]), tc, equity, day, allowed, st.setdefault("blocked", {}))
        except Exception as e:
            led.d["last_note"] = f"Waiting for daily prices: {str(e)[:140]}"
            log_activity("error", led.d["last_note"], mode=mode)
            led.save()
            _snapshot(led, st, prices, market, equity, mcfg, tc, t, block, [str(e)[:160]])
            return led
        forget(led, broker, live)
        st.update(key=key, day=str(day), decided=iso(t), coins=rows, skipped=bool(block))
        sells, buys = {}, []
        for s, r in rows.items():
            pos = led.d["positions"].get(s)
            px = prices.get(s) or market.price(s, mode)
            prices[s] = px
            have, want = (pos["qty"] * px if pos else 0.0), r["want"] * equity
            if have and want and abs(want - have) < T.BAND * have:
                r["action"] = "keep"
            elif want < have:
                full = want == 0 or not pos.get("trend")
                if full or have - want >= tc["min_order_usd"]:
                    sells[s] = 1.0 if full else 1 - want / have
                    r["action"] = "sell" if full else "trim"
                else:
                    r["action"] = "keep"
                if full and want >= tc["min_order_usd"]:                     # an old day trade in a coin the trend also likes: start clean
                    sells.pop(s)
                    pos.update(trend=True, take_profit=None, maker_tp=None, max_hold_hours=None, trail_pct=None, strategy="trend")
                    r["action"] = "keep"
            elif want > have and want - have >= tc["min_order_usd"]:
                buys.append((s, want - have))
                r["action"] = "buy"
            else:
                r["action"] = "too small" if want else "wait"
            if pos and pos.get("trend") is None and s not in sells:
                pos.update(trend=True, take_profit=None, maker_tp=None, max_hold_hours=None, trail_pct=None, strategy="trend")
        st["sell"], st["buy"] = sells, [] if block else buys
        up = [s.split("/")[0] for s, r in rows.items() if r["want"] and r.get("action") != "too small"]
        log_activity("scan", f"Daily decision from the {day} close: " + ("Bitcoin is under its 100-day average, so stay in cash. " if not st["btc"]["up"] else f"own {', '.join(up)}. " if up else "the big coins' trends are too weak to buy, so stay in cash. ") + (f"Selling {len(sells)}, buying {len(buys)}." if sells or buys else "Nothing to change."), mode=mode)
        led.save()
    for s, f in list((st.get("sell") or {}).items()):
        if s not in led.d["positions"]:
            st["sell"].pop(s)
        elif _sell(s, f, led, broker, market, mode, trading, live, mcfg, now_ts, (st["coins"].get(s) or {})):
            st["sell"].pop(s)
            led.save()
    # waiting buy orders
    for s, o in list(orders.items()):
        _manage(s, o, orders, led, broker, market, mode, trading, live, mcfg, now_ts, st, bool(block))
    if not st.get("sell") and st.get("buy") and not block:
        cash = led.d["cash"] - sum(o["usd"] for o in orders.values())
        if live and broker.cash() is not None:
            cash = min(cash, broker.cash())
        tot = sum(u for _, u in st["buy"])
        k = min(1.0, max(0.0, cash) * 0.985 / tot) if tot else 0
        for s, u in st.pop("buy"):
            if u * k >= tc["min_order_usd"]:
                _place(s, u * k, orders, led, broker, market, mode, trading, live, mcfg, now_ts, st)
        st["buy"] = []
        led.save()
    for p in led.d["positions"].values():
        if p.get("trend"):
            p["stop"] = T.stop_level(p["entry_price"], p.get("high") or 0)
    for s in led.d["positions"]:
        prices[s] = prices.get(s) or market.price(s, mode)
    eq = led.equity(prices)
    led.d["last_equity"], led.d["last_prices"] = eq, {s: prices[s] for s in prices}
    n = len(led.d["positions"])
    led.d["last_note"] = (f"Trend following: holding {n} coin{'s' if n != 1 else ''}. " if n else "Trend following: in cash, " + ("the big coins' trends are too weak to buy. " if (st.get("btc") or {}).get("up", True) else f"waiting for Bitcoin to close above {st['btc']['average']:,.0f}. ")) + f"Next decision after 00:00 UTC." + (f" Not buying: {block}." if block else "")
    led.save()
    _snapshot(led, st, prices, market, eq, mcfg, tc, t, block, errs)
    return led


def _protect(led, broker, market, mode, trading, live, mcfg, now_ts, st, prices):
    """The loss limit and the profit protection, checked at every look at the price."""
    for s, p in list(led.d["positions"].items()):
        if not p.get("trend"):
            continue
        px = prices.get(s) or market.price(s, mode)
        lv = T.stop_level(p["entry_price"], p.get("high") or 0)
        if px > lv:
            p["high"] = max(p.get("high") or 0, px)
            continue
        why = "protected profit: it was up 10% or more and fell back" if lv > p["entry_price"] else f"loss limit: {T.LOSS:g}% under cost"
        o = led.d["orders"].get(s)
        if o:                                                                # pull the waiting order, but book what it already bought
            _manage(s, o, led.d["orders"], led, broker, market, mode, trading, live, mcfg, now_ts, st, True)
        st["buy"] = [b for b in st.get("buy") or [] if b[0] != s]
        if _sell(s, 1.0, led, broker, market, mode, trading, live, mcfg, now_ts, {}, why):
            st.setdefault("blocked", {})[s] = px
            led.save()


def _live_block(st, equity, t):
    try:
        p = json.loads((ROOT / "state" / "ledger_paper_crypto.json").read_text())["trend"]["since"]
        d = (t - datetime.fromisoformat(p)).total_seconds() / 86400
    except Exception:
        d = 0
    if d < LIVE_AFTER_DAYS:
        return f"real money needs {LIVE_AFTER_DAYS} days of practice first ({d:.0f} so far)"
    if equity < st["peak"] * (1 - LIVE_MAX_DROP / 100):
        return f"account is more than {LIVE_MAX_DROP:g}% below its peak"
    return ""


def _why(r):
    n = sum(m["in"] for m in r.get("models", []))
    return f"trend: {n} of {len(T.LOOKBACKS)} models say up"


def _sell(s, f, led, broker, market, mode, trading, live, mcfg, now_ts, r, why=None):
    pos = led.d["positions"][s]
    qty = pos["qty"] * f
    try:
        res = broker.sell(s, qty)
    except Exception as e:
        notify.send(f"{mode}: SELL ERROR {s}", f"{type(e).__name__}: {e}\nThe bot will retry.")
        return False
    if res == "missing":
        led.close(s, pos["entry_price"])
        notify.send(f"{mode}: {s} not found at broker", "Did you sell it by hand? It was removed from the bot's records.")
        return True
    if not res:
        notify.send(f"{mode}: SELL FAILED {s}", "Too small to sell or not filled. It is looked at again tomorrow.")
        return True
    px, done = res
    fee = 0.0 if live else S.fees(mcfg)[1] / 100
    net = px if live else px * (1 - S.costs(mcfg)["slip"] / 100) * (1 - fee)
    if f >= 1 or done >= pos["qty"] * 0.999:
        pnl = led.close(s, net)
    else:
        pnl = led.reduce(s, done, net)
    _fee(led, now_ts, done * px * fee, "taker", done * px)
    was_day = not pos.get("trend")
    btc = led.d["trend"].get("btc") or {}
    if why:
        pass
    elif was_day:
        why = "switched from day trading to trend following"
    elif not btc.get("up", True):
        why = "Bitcoin is under its 100-day average: moving to cash"
    else:
        why = ("no longer trending" if f >= 1 else "smaller position: weaker trend or wilder price") + f" ({_why(r)[7:]})"
    led.d.setdefault("exits", []).append({"t": now_ts, "sym": s, "strategy": pos.get("strategy"), "pnl": round(pnl, 4), "why": why[:40]})
    led.d["exits"] = led.d["exits"][-60:]
    led.d["last_trade_ts"] = now_ts
    log_trade({"time": iso(), "trading": trading, "mode": mode, "symbol": s, "side": "sell", "qty": done, "price": px, "usd": round(done * net, 2), "pnl_usd": round(pnl, 2), "reason": why})
    log_activity("sell", f"SOLD {s} (${done * net:.2f}): {why} ({pnl:+.2f} USD)", symbol=s, mode=mode)
    notify.send(f"{mode}: SOLD {s} ({pnl:+.2f})", f"{why}\nProfit/loss {pnl:+.2f} USD after fees.")
    return True


def _place(s, usd, orders, led, broker, market, mode, trading, live, mcfg, now_ts, st):
    q = market.quote(s) if hasattr(market, "quote") else None
    lim = q[0] if q else market.price(s, mode)
    txid = broker.place_limit(s, usd, lim, WAIT_S) if live else None
    if live and not txid:
        return _instant(s, usd, led, broker, mode, trading, live, mcfg, now_ts, st)
    orders[s] = {"trend": True, "limit": lim, "usd": usd, "t": now_ts, "exp": now_ts + WAIT_S, "txid": txid}
    log_activity("scan", f"ORDER: buy {s} for ${usd:.2f} at {lim:,.6g}. Waits up to an hour for the lower fee, then buys at once.", symbol=s, mode=mode)


def _manage(s, o, orders, led, broker, market, mode, trading, live, mcfg, now_ts, st, stop):
    over = now_ts >= o["exp"] or stop
    if live:
        state, eff, qty = broker.limit_status(s, o["txid"])
        if state == "open" and over:
            broker.cancel(o["txid"])
            state, eff, qty = broker.limit_status(s, o["txid"])
        if state == "open":
            return
        orders.pop(s)
        if qty > 0:
            _book(s, eff, qty, o["limit"], "maker", led, mode, trading, now_ts, st)
        left = o["usd"] - eff * qty
    else:
        m1 = market.bars(s, mode, interval=1)
        m1 = m1[(m1.index >= pd.Timestamp(o["t"], unit="s", tz="UTC").ceil("min")) & (m1.index < pd.Timestamp(o["exp"], unit="s", tz="UTC"))]
        if len(m1) and float(m1["low"].min()) < o["limit"] * 0.9998:
            orders.pop(s)
            eff = o["limit"] * (1 + S.fees(mcfg)[0] / 100)
            _book(s, eff, o["usd"] / eff, o["limit"], "maker", led, mode, trading, now_ts, st)
            left = 0
        elif over:
            orders.pop(s)
            left = o["usd"]
        else:
            return
    if left >= 5 and not stop:
        _instant(s, left, led, broker, mode, trading, live, mcfg, now_ts, st)
    led.save()


def _instant(s, usd, led, broker, mode, trading, live, mcfg, now_ts, st):
    r = broker.buy(s, mode, usd)
    if not r:
        return
    px, qty = r
    eff = px
    if not live:
        eff = px * (1 + S.costs(mcfg)["slip"] / 100) * (1 + S.fees(mcfg)[1] / 100)
        qty = usd / eff
    _book(s, eff, qty, px, "taker", led, mode, trading, now_ts, st)


def _book(s, eff, qty, ref, kind, led, mode, trading, now_ts, st):
    """eff: price including fees."""
    usd, r = eff * qty, (st.get("coins") or {}).get(s) or {}
    p = led.d["positions"].get(s)
    if p:
        q = p["qty"] + qty
        p.update(entry_price=(p["entry_price"] * p["qty"] + usd) / q, ref=(p.get("ref", p["entry_price"]) * p["qty"] + ref * qty) / q, qty=q)
        led.d["cash"] -= usd
    else:
        led.open(s, qty, eff, 0.0, None, cost=usd)
        led.d["positions"][s].update(trend=True, strategy="trend", ref=ref, high=ref)
    why = _why(r)
    led.d["positions"][s]["why"] = why
    _fee(led, now_ts, usd - ref * qty, kind, ref * qty)
    led.d["trades_today"] = led.d.get("trades_today", 0) + 1
    led.d["last_trade_ts"] = now_ts
    log_trade({"time": iso(), "trading": trading, "mode": mode, "symbol": s, "side": "buy", "qty": qty, "price": ref, "usd": round(usd, 2), "pnl_usd": "", "reason": why + (" (waiting order)" if kind == "maker" else " (instant order)")})
    log_activity("buy", f"BOUGHT {s} (${usd:.2f}): {why}", symbol=s, mode=mode)
    notify.send(f"{mode}: BOUGHT {s} (${usd:.2f})", why)


def _snapshot(led, st, prices, market, equity, mcfg, tc, t, block, errs):
    rows = []
    for s, r in (st.get("coins") or {}).items():
        px = prices.get(s) or getattr(market, "_px", {}).get(s) or r["close"]
        p = led.d["positions"].get(s)
        buy = [m["buy_above"] for m in r["models"] if m["buy_above"]]
        sell = [m["sell_below"] for m in r["models"] if m["in"]]
        rows.append({"sym": s, "price": px, "close": r["close"], "up": sum(m["in"] for m in r["models"]), "of": len(r["models"]), "models": [[m["days"], int(m["in"])] for m in r["models"]], "picked": r["picked"], "vol": r["vol"], "want": round(r["want"] * equity, 2), "action": r.get("action"),
                     "have": round(p["qty"] * px, 2) if p else 0, "net_pct": round((px * (1 - (S.fees(mcfg)[1] + S.DEFAULT_SLIP_PCT) / 100) / p["entry_price"] - 1) * 100, 2) if p else None, "stop": T.stop_level(p["entry_price"], p.get("high") or 0) if p else None, "cost": p["entry_price"] if p else None, "protected": bool(p) and (p.get("high") or 0) >= p["entry_price"] * (1 + T.PROTECT / 100), "blocked": (st.get("blocked") or {}).get(s), "next_buy": min(buy) if buy else None, "first_sell": max(sell) if sell else None, "last_sell": min(sell) if sell else None})
    rows.sort(key=lambda r: (not r["have"], not r["picked"], -r["up"]))
    nxt = datetime(t.year, t.month, t.day, tzinfo=timezone.utc) + timedelta(days=1)
    out = {"v": 1, "time": iso(t), "day": st.get("day"), "decided": st.get("decided"), "next": iso(nxt), "since": st["since"], "start_equity": st["start_equity"], "peak": round(st["peak"], 2), "equity": round(equity, 2), "cash": round(led.d["cash"], 2), "block": block, "errors": errs, "btc": st.get("btc"), "rules": {"loss": T.LOSS, "protect": T.PROTECT, "btc_days": T.BTC_DAYS}, "coins": rows, "settings": tc,
           "orders": [{"sym": s, "usd": round(o["usd"], 2), "limit": o["limit"], "until": iso(datetime.fromtimestamp(o["exp"], timezone.utc))} for s, o in (led.d.get("orders") or {}).items()], "money": _money(led, mcfg, time.time(), {})}
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(out))
    tmp.replace(OUT)
