"""Trade-by-trade autopsy of every closed trade, using Kraken's own tick history. Writes state/autopsy.json. Nothing is guessed: a trade
whose ticks can't be fetched is listed as missing."""
import csv
import json
import re
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import data, exits as X, settings, strategies as S

STATE, LOGS = settings.ROOT / "state", settings.ROOT / "logs"
LEVELS = [.25, .5, .75, 1, 1.25, 1.5, 1.75, 2, 2.5, 3, 3.5, 4, 4.5, 5, 5.5, 6, 7, 8, 10]
PRE, POST = 6 * 3600, 6 * 3600


def closed_trades():
    """Pairs buys with their sells (partial sales are combined)."""
    out, pos = [], {}
    for r in csv.DictReader(open(LOGS / "trades.csv")):
        if r["mode"] != "crypto" or r["trading"] != "paper":
            continue
        t, q, px = datetime.fromisoformat(r["time"]).timestamp(), float(r["qty"]), float(r["price"])
        if r["side"] == "buy":
            pos[r["symbol"]] = {"sym": r["symbol"], "t0": t, "px": px, "qty": q, "usd": float(r["usd"]), "why_in": r["reason"], "sold": 0.0, "got": 0.0, "pnl": 0.0}
        elif r["symbol"] in pos:
            p = pos[r["symbol"]]
            p["sold"] += q; p["got"] += q * px; p["pnl"] += float(r["pnl_usd"] or 0)
            if p["sold"] >= p["qty"] * 0.995:
                p.update(t1=t, out=p["got"] / p["sold"], why_out=r["reason"])
                w = p["why_in"]
                p["strategy"] = re.split(r" in | on the ", w)[0].replace(" ", "_")
                p["engine"] = "2.0" if " on the " in w else "1.0"
                out.append(pos.pop(r["symbol"]))
    return out


def ticks(sym, t0, t1, cache={}):
    """Every real trade on Kraken between two moments: time, price, signed size."""
    m = data.Market()
    rows, since = [], int(t0 * 1e9)
    for _ in range(60):
        r = data._kget("Trades", {"pair": m._pair(sym), "since": since, "count": 1000})
        k = next(x for x in r if x != "last")
        rows += [(float(x[2]), float(x[0]), float(x[1]) * (1 if x[3] == "b" else -1)) for x in r[k]]
        if not r[k] or len(r[k]) < 1000 or rows[-1][0] > t1:
            break
        since = int(r["last"])
    a = np.array([x for x in rows if x[0] <= t1])
    return a, bool(len(a)) and (rows[-1][0] > t1 or len(r[k]) < 1000)


def minutes(a, t0, t1):
    s = pd.DataFrame(a, columns=["t", "p", "q"])
    s.index = pd.to_datetime(s.t, unit="s", utc=True)
    g = s.p.resample("1min").ohlc()
    g["volume"] = s.q.abs().resample("1min").sum()
    g["delta"] = s.q.resample("1min").sum()
    full = pd.date_range(pd.Timestamp(t0, unit="s", tz="UTC").ceil("min"), pd.Timestamp(t1, unit="s", tz="UTC").floor("min"), freq="1min")
    g = g.reindex(full)
    g["close"] = g.close.ffill()
    for k in ("open", "high", "low"):
        g[k] = g[k].fillna(g.close)
    return g.fillna({"volume": 0, "delta": 0}).dropna()


def examine(t, btc, fees):
    end = min(t["t1"] + POST, time.time() - 60)
    a, whole = ticks(t["sym"], t["t0"] - PRE, end)
    if len(a) < 30:
        return {**{k: t[k] for k in ("sym", "strategy", "pnl")}, "missing": f"only {len(a)} ticks on record"}
    m = minutes(a, t["t0"] - PRE, end)
    at = lambda s: pd.Timestamp(s, unit="s", tz="UTC")
    pre, hold, post = m[m.index < at(t["t0"])], a[(a[:, 0] >= t["t0"]) & (a[:, 0] <= t["t1"])], a[a[:, 0] > t["t1"]]
    if len(pre) < 60 or len(hold) < 2:
        return {**{k: t[k] for k in ("sym", "strategy", "pnl")}, "missing": "too little data around the trade"}
    px, out = t["px"], t["out"]
    q = m.resample("15min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    qp = q[q.index < at(t["t0"])]
    atr = float((qp.high - qp.low).tail(14).mean()) / px * 100
    chg = lambda s, n: (s.close.iloc[-1] / s.close.iloc[-1 - n] - 1) * 100 if len(s) > n else None
    vw = float((pre.close * pre.volume).sum() / max(pre.volume.sum(), 1e-12))
    up, dn = (hold[:, 1] / px - 1) * 100, (hold[:, 1] / px - 1) * 100
    be = X.break_even(px, *fees[:2])
    after = post[:, 1] if len(post) else np.array([out])
    b0, b1, b4 = (float(btc.close.asof(at(x))) for x in (t["t0"], t["t1"], t["t0"] - 4 * 3600))
    cost = fees[0] + fees[1] * out / px
    gross = (out / px - 1) * 100
    x = {"sym": t["sym"], "strategy": t["strategy"], "engine": t["engine"], "in": datetime.fromtimestamp(t["t0"], timezone.utc).isoformat(timespec="minutes"), "usd": round(t["usd"], 2), "booked_pnl": round(t["pnl"], 2),
         "gross": round(gross, 2), "net": round((out * (1 - fees[1] / 100)) / (px * (1 + fees[0] / 100)) * 100 - 100, 2), "cost": round(cost, 2), "held_min": round((t["t1"] - t["t0"]) / 60), "why_out": t["why_out"][:40],
         "atr15": round(atr, 2), "mfe": round(up.max(), 2), "mae": round(dn.min(), 2), "min_to_high": round((hold[up.argmax(), 0] - t["t0"]) / 60), "min_to_low": round((hold[dn.argmin(), 0] - t["t0"]) / 60),
         "ret1h": round(chg(pre, 60) or 0, 2), "ret15m": round(chg(pre, 15) or 0, 2), "ret15m_before": round((pre.close.iloc[-16] / pre.close.iloc[-31] - 1) * 100, 2), "below_6h_high": round((px / pre.high.max() - 1) * 100, 2), "above_6h_low": round((px / pre.low.min() - 1) * 100, 2),
         "vwap_dist_atr": round((px / vw - 1) * 100 / max(atr, .01), 2), "rvol": round(float(pre.volume.tail(15).mean() / max(pre.volume.median(), pre.volume.mean() * .1, 1e-12)), 1), "delta15": round(float(pre.delta.tail(15).sum() / max(pre.volume.tail(15).sum(), 1e-12)), 2),
         "btc_before_4h": round((b0 / b4 - 1) * 100, 2), "btc_during": round((b1 / b0 - 1) * 100, 2), "after_max": round((after.max() / out - 1) * 100, 2), "after_last": round((after[-1] / out - 1) * 100, 2), "after_hours": round((end - t["t1"]) / 3600, 1), "ticks_complete": whole}
    x["back_above_entry"] = bool(after.max() >= px)
    x["was_net_profitable"] = bool(hold[:, 1].max() >= be)
    x["tags"] = [k for k, v in {
        "bought within 1% of the 6h high": x["below_6h_high"] > -1.0, "already stretched (over 2 normal swings above average price)": x["vwap_dist_atr"] > 2, "momentum was already fading": x["ret15m"] < x["ret15m_before"] and x["ret1h"] > 0,
        "bitcoin falling at entry": x["btc_before_4h"] < -0.5, "bitcoin fell during the trade": x["btc_during"] < -0.5, "went straight down (never up 0.5%)": x["mfe"] < 0.5, "was in real profit, then lost": x["was_net_profitable"] and x["net"] < 0,
        "lost only because of fees": gross > 0 and x["net"] < 0, "price came back above entry after selling": x["net"] < 0 and x["back_above_entry"], "coin barely moves": atr < 0.25}.items() if v]
    # what if we had waited, or used other exits? Same tick data, only what was knowable at the time.
    fw = m[m.index >= at(t["t0"]).ceil("min")]
    alt = {}
    c = {"maker": fees[0], "taker": fees[2], "half_spread": .05, "slip": .05}
    H = len(fw)
    if H > 30:
        P = lambda k=0, p=None: {"o": fw.open.to_numpy()[None, k:], "h": fw.high.to_numpy()[None, k:], "l": fw.low.to_numpy()[None, k:], "c": fw.close.to_numpy()[None, k:], "px": np.array([p or px]), "atr": np.array([atr / 100 * px]), "fee_in": np.array([fees[0]]), "resting": np.array([False])}
        base = {"sl": 2, "tp": 6}
        for name, cf in {"6% target / 2% stop": base, "with profit lock": {**base, "ladder": X.LADDER}, "sell in parts": {**base, "tp": None, "tp_atr": 99, "partial": X.PARTIAL, "trail": 3, "trail_after": 1.5}, "early exit": {**base, "cut": 1},
                         "3% target / 1.5% stop": {"sl": 1.5, "tp": 3}, "1.5% target / 1% stop": {"sl": 1, "tp": 1.5}, "stop at 2 normal swings": {"sl_atr": 2, "tp_atr": 6}}.items():
            alt[name] = round(float(X.run(P(), cf, c)["net"][0]), 2)
        for s in (5, 15, 30, 60, 180, 300, 600):
            w = a[a[:, 0] >= t["t0"] + s]
            if len(w):
                k = int(np.searchsorted(fw.index.asi8 // 10 ** 9, t["t0"] + s))
                if H - k > 20:
                    alt[f"buy {s if s < 60 else s // 60} {'sec' if s < 60 else 'min'} later"] = round(float(X.run(P(k, w[0, 1]), base, c)["net"][0]), 2)
    x["alternatives"] = alt
    return x


def share(xs, f):
    return round(sum(map(f, xs)) / len(xs) * 100) if xs else None


def main():
    cfg = settings.load()
    mk, tk = S.fees(settings.effective_mode(cfg, "crypto"))
    T = closed_trades()
    print(f"{len(T)} closed trades", flush=True)
    btc = data.Market().bars("BTC/USD", "crypto", interval=15)
    rows, miss = [], []
    for t in T:
        fee_in = mk if t["engine"] == "2.0" else tk              # engine 1.0 bought with market orders
        try:
            r = examine(t, btc, (fee_in, tk, tk))
        except Exception as e:
            r = {"sym": t["sym"], "strategy": t["strategy"], "pnl": t["pnl"], "missing": f"{type(e).__name__}: {str(e)[:80]}"}
        (miss if "missing" in r else rows).append(r)
        print(r["sym"], r.get("net"), r.get("mfe"), r.get("missing", ""), flush=True)
    lose = [r for r in rows if r["net"] < 0]
    tags = sorted({k for r in rows for k in r["tags"]})
    rep = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "trades": len(T), "examined": len(rows), "missing": miss, "fees": {"maker": mk, "taker": tk},
           "summary": {}, "tags": [{"tag": k, "all": sum(k in r["tags"] for r in rows), "losers": sum(k in r["tags"] for r in lose), "avg_net": round(float(np.mean([r["net"] for r in rows if k in r["tags"]])), 2)} for k in tags],
           "reached": [{"level": v, "pct": share(rows, lambda r: r["mfe"] >= v)} for v in LEVELS], "alternatives": {}, "rows": rows}
    for eng in ("1.0", "2.0", "all"):
        g = [r for r in rows if eng in (r["engine"], "all")]
        if g:
            w = [r["net"] for r in g if r["net"] > 0]; ls = [r["net"] for r in g if r["net"] <= 0]
            rep["summary"][eng] = {"trades": len(g), "win_rate": share(g, lambda r: r["net"] > 0), "avg_gross": round(float(np.mean([r["gross"] for r in g])), 2), "avg_net": round(float(np.mean([r["net"] for r in g])), 2), "avg_cost": round(float(np.mean([r["cost"] for r in g])), 2),
                                   "avg_win": round(float(np.mean(w)), 2) if w else None, "avg_loss": round(float(np.mean(ls)), 2) if ls else None, "profit_factor": round(sum(w) / -sum(ls), 2) if ls and w else 0, "fees_usd": round(sum(r["usd"] * r["cost"] / 100 for r in g), 2),
                                   "gross_usd": round(sum(r["usd"] * r["gross"] / 100 for r in g), 2), "net_usd": round(sum(r["usd"] * r["net"] / 100 for r in g), 2), "median_mfe": round(float(np.median([r["mfe"] for r in g])), 2), "median_mae": round(float(np.median([r["mae"] for r in g])), 2)}
    names = list(dict.fromkeys(k for r in rows for k in r["alternatives"]))
    rep["alternatives"] = [{"name": k, "trades": sum(k in r["alternatives"] for r in rows), "avg_net": round(float(np.mean([r["alternatives"][k] for r in rows if k in r["alternatives"]])), 2)} for k in names]
    by = {}
    for r in rows:
        by.setdefault(r["sym"], []).append(r["net"])
    rep["coins"] = sorted(({"sym": k, "trades": len(v), "avg_net": round(float(np.mean(v)), 2)} for k, v in by.items()), key=lambda r: r["avg_net"] * r["trades"])
    STATE.mkdir(exist_ok=True)
    (STATE / "autopsy.json").write_text(json.dumps(rep))
    print(json.dumps({k: v for k, v in rep.items() if k not in ("rows",)}, indent=0)[:6000])


if __name__ == "__main__":
    main()
