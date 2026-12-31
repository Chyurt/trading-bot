"""Trend following, buy only, no leverage. Trend rules after Zarattini, Pagani & Barbon (2025), "Catching Crypto Trends"; the changes below were
chosen from tests on 2018 to 2026 prices (see study()).

1. Four trends per coin (20, 30, 60 and 90 days). One turns up when the daily close is the highest of its period, and down when the close falls
   below a stop that only rises (the middle of the period's price channel). More trends up = a bigger position; wild coins get smaller ones.
2. Buy only while Bitcoin closes above its 100-day average. Otherwise hold cash.
3. Watched all day: sell when a coin is 10% under its cost, and once it has been up 10%, never let it turn into a loss.
   After that the coin is bought again only at a new 20-day high above the sale price, or when a fresh trend starts.

The history study and the live bot share these functions, so what is tested is what is traded."""
import json
import math
import sys
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import lab, settings, strategies as S

VERSION = "2"
PAPER = (5, 10, 20, 30, 60, 90, 150, 250, 360)      # the published set
LOOKBACKS = (20, 30, 60, 90)
BTC_DAYS, LOSS, PROTECT, COVER = 100, 10.0, 10.0, 1.013   # COVER: a sale at cost x 1.013 pays all fees
VOL_DAYS, BAND = 90, 0.20
DEFAULTS = {"coins": 5, "vol_target": 0.50, "band": BAND, "min_volume_usd": 5e6}
STATE = settings.ROOT / "state"
COINS = lab.COINS + ["EOS", "NEO", "IOTA", "XTZ", "DASH", "ZEC", "VET", "MATIC", "ICP", "HBAR", "SHIB", "PEPE", "BONK", "WIF", "SUI", "APT", "ARB", "OP", "RUNE", "KSM", "CRV", "MKR", "SNX", "COMP", "YFI",
                     "AXS", "MANA", "GALA", "FTM", "EGLD", "HNT", "ANC", "MIR", "QTUM", "TAO", "WLD", "TIA", "SEI", "JUP", "ENA", "ONDO", "RENDER", "PENDLE", "TRUMP", "BSV", "BTT"]


def walk(c, k):
    """One model over a price history. Returns (in or out after each close, its stop, the close it needs to buy)."""
    n = len(c)
    s = pd.Series(c)
    hi, lo = s.rolling(k).max().to_numpy(), s.rolling(k).min().to_numpy()
    on, stop, was, stops = False, 0.0, np.zeros(n, bool), np.zeros(n)
    for i in range(k, n):
        mid = (hi[i] + lo[i]) / 2
        if on:
            stop = max(stop, mid)
            if c[i] < stop:
                on = False
        if not on and c[i] >= hi[i] and c[i] > mid:
            on, stop = True, mid
        if on:
            was[i], stops[i] = True, stop
    return was, stops, hi


def signals(close, lookbacks=LOOKBACKS):
    """close: daily closes (Series). Returns (share of models that are in after each close, the highest of their stops)."""
    c = close.to_numpy(float)
    tot, top = np.zeros(len(c)), np.zeros(len(c))
    for k in lookbacks:
        was, stops, _ = walk(c, k)
        tot += was
        top = np.maximum(top, stops)
    return pd.Series(tot / len(lookbacks), close.index), pd.Series(top, close.index)


def models(close):
    """Where each model stands today, for the live bot and the dashboard."""
    c = close.to_numpy(float)
    out = []
    for k in LOOKBACKS:
        if len(c) <= k:
            out.append({"days": k, "in": False, "sell_below": None, "buy_above": None})
            continue
        was, stops, hi = walk(c, k)
        out.append({"days": k, "in": bool(was[-1]), "sell_below": float(stops[-1]) if was[-1] else None, "buy_above": None if was[-1] else float(max(c[-k + 1:]))})
    return out


def volatility(close):
    return close.pct_change(fill_method=None).rolling(VOL_DAYS, min_periods=30).std() * math.sqrt(365)


def targets(sig, vol, liquid, n_coins, vol_target):
    """One day's wanted share of the account per coin: the n most traded coins, each allowed 1/n of the account at the target volatility."""
    pick = liquid.dropna().sort_values(ascending=False).index[:n_coins]
    w = {}
    for k in pick:
        s, v = sig.get(k, 0), vol.get(k, np.nan)
        if s > 0 and v == v and v > 0:
            w[k] = float(s) * min(1.0, vol_target / float(v)) / n_coins if vol_target else float(s) / n_coins
    return w


def stop_level(cost, best, loss=LOSS, protect=PROTECT):
    """The price at which a holding is sold at once. cost includes the buying fee, best is the highest price since buying."""
    lv = cost * (1 - loss / 100) if loss else 0.0
    if protect and best >= cost * (1 + protect / 100) * (1 - 1e-12):
        lv = max(lv, cost * COVER)
    return lv


def may_return(share, close, high20, sold_at):
    """After a stop: only a fresh trend, or a new 20-day high above the price it was sold at."""
    return share == 0 or (close >= high20 and close > sold_at)


# ------------------------------------------------------------------ history
class Hist:
    def __init__(self, daily):
        ix = pd.date_range(min(x.index[0] for x in daily.values()), max(x.index[-1] for x in daily.values()), freq="D")
        self.ix, self.cols = ix, list(daily)
        self.C, self.H, self.L, self.O, v = (pd.DataFrame({c: x[k] for c, x in daily.items()}).reindex(ix) for k in ("close", "high", "low", "open", "volume"))
        self.adv = (self.C * v).rolling(30, min_periods=20).median()
        one = {c: self.C[c].dropna() for c in self.cols}
        self.vol = pd.DataFrame({c: volatility(x) for c, x in one.items()}).reindex(ix)
        self.high20 = self.C.rolling(20).max()
        tr = np.maximum(self.H - self.L, np.maximum((self.H - self.C.shift(1)).abs(), (self.L - self.C.shift(1)).abs()))
        self.atr = tr.rolling(20, min_periods=10).mean()
        self.on = {k: pd.DataFrame({c: pd.Series(walk(x.to_numpy(float), k)[0].astype(float), x.index) for c, x in one.items()}).reindex(ix).fillna(0) for k in PAPER}

    def share(self, ks=LOOKBACKS):
        return sum(self.on[k] for k in ks) / len(ks)

    def btc_up(self, n=BTC_DAYS):
        b = self.C["BTC"].ffill()
        return (b > b.rolling(n).mean()).astype(float)


def simulate(h, share, n_coins=5, vol_target=.5, gate=None, stop=None, target=None, fee_in=.004, fee_out=.009, slip=.001, start=1000.0, min_order=5.0, min_vol=5e6, only=None, i0=370, late=0):
    """Day by day with real cash. Decided at a daily close, traded at that price plus costs. Stops are checked against each day's low and assumed to
    come before the day's high. stop: ("shipped", loss, protect) | ("trail", %) | ("atr", x). target: (gain %, share sold)."""
    if late:
        share, gate = share.shift(late).fillna(0), None if gate is None else gate.shift(late).fillna(0)
    P, R = h.C.ffill().to_numpy(), h.C.notna().to_numpy()
    H, L, O, A, S_, V, Q, H20 = (x.to_numpy() for x in (h.H, h.L, h.O, h.atr, share, h.vol, h.adv, h.high20))
    G = None if gate is None else gate.to_numpy()
    N = len(h.cols)
    q, avg, best, blocked, sold = np.zeros(N), np.zeros(N), np.zeros(N), np.zeros(N, bool), np.zeros(N)
    took = np.zeros(N, bool)
    cash, eq, inv, res, n_tr, fees_ = start, [], [], [], 0, 0.0
    fixed = [h.cols.index(c) for c in only] if only else None

    def sell(j, f, px, fee):
        nonlocal cash, n_tr, fees_
        x = q[j] * f
        cash += x * px * (1 - fee)
        fees_ += x * px * fee
        res.append(px * (1 - fee) / avg[j] - 1)
        q[j] = 0 if f >= 1 else q[j] - x
        took[j] = took[j] and f < 1
        n_tr += 1
    for t in range(i0, len(h.ix)):
        for j in np.flatnonzero(q > 0):
            if not R[t, j]:
                if not R[t:t + 7, j].any():                         # delisted: half of the last price is lost
                    sell(j, 1.0, P[t, j] * .5, 0)
                continue
            lv = 0.0
            if stop:
                lv = stop_level(avg[j], best[j], stop[1], stop[2]) if stop[0] == "shipped" else best[j] * (1 - stop[1] / 100) if stop[0] == "trail" else best[j] - stop[1] * A[t - 1, j]
            if lv > 0 and L[t, j] <= lv:
                px = min(O[t, j], lv)
                sell(j, 1.0, px * (1 - slip), fee_out)
                blocked[j], sold[j] = True, px
                continue
            if target and not took[j] and H[t, j] >= avg[j] * (1 + target[0] / 100):
                px = max(O[t, j], avg[j] * (1 + target[0] / 100))
                sell(j, target[1], px, fee_in)
                if target[1] >= 1:
                    blocked[j], sold[j] = True, px
                else:
                    took[j] = True
            best[j] = max(best[j], H[t, j])
        c = P[t]
        val = np.where(q > 0, q * np.nan_to_num(c), 0.0)
        tot = cash + val.sum()
        for j in np.flatnonzero(blocked):
            if may_return(S_[t, j], c[j], H20[t, j], sold[j]):
                blocked[j] = False
        want = np.zeros(N)
        if G is None or G[t] > 0:
            liq = np.where(R[t] & (Q[t] >= min_vol), Q[t], -1.0)
            for j in (fixed if fixed is not None else np.argsort(-liq)[:n_coins]):
                if (fixed is None and liq[j] <= 0) or not R[t, j] or blocked[j] or not V[t, j] > 0:
                    continue
                want[j] = S_[t, j] * (min(1.0, vol_target / V[t, j]) if vol_target else 1.0) / (len(fixed) if fixed else n_coins) * tot
        for j in np.argsort(want - val):
            dv = want[j] - val[j]
            if val[j] > 0 and want[j] > 0 and abs(dv) < BAND * val[j]:
                continue
            if dv < 0:
                if want[j] == 0 or -dv >= min_order:
                    sell(j, 1.0 if want[j] == 0 else -dv / val[j], c[j], fee_out)
            elif dv > 0 and not took[j]:
                usd = min(dv, cash / (1 + fee_in))
                if usd < min_order:
                    continue
                if q[j] == 0:
                    best[j] = c[j]
                x = usd / c[j]
                avg[j] = (avg[j] * q[j] + usd * (1 + fee_in)) / (q[j] + x)
                q[j] += x
                cash -= usd * (1 + fee_in)
                fees_ += usd * fee_in
                n_tr += 1
        val = np.where(q > 0, q * np.nan_to_num(c), 0.0)
        eq.append(cash + val.sum())
        inv.append(val.sum() / eq[-1])
    r = np.array(res) if res else np.zeros(1)
    w = r > 0
    ix = h.ix[i0:]
    return pd.Series(eq, ix), {"trades": n_tr, "win_rate": round(float(w.mean()) * 100), "avg_win": round(float(r[w].mean()) * 100, 1) if w.any() else 0, "avg_loss": round(float(r[~w].mean()) * 100, 1) if (~w).any() else 0, "invested": pd.Series(inv, ix), "fees_pct": round(fees_ / start * 100, 1)}


def measure(s, inv=None):
    r = s.pct_change().dropna()
    yrs = max(len(s) / 365, .01)
    out = {"return": round((s.iloc[-1] / s.iloc[0] - 1) * 100, 1), "per_year": round(((s.iloc[-1] / s.iloc[0]) ** (1 / yrs) - 1) * 100, 1), "max_dd": round(float((s / s.cummax() - 1).min() * 100), 1), "sharpe": round(float(r.mean() / r.std() * math.sqrt(365)), 2) if r.std() > 0 else 0}
    if inv is not None:
        out["invested"] = round(float(inv.mean() * 100))
    return out


def years(s):
    y = s.groupby(s.index.year).last()
    b = pd.concat([pd.Series([s.iloc[0]], [y.index[0] - 1]), y])
    return {int(k): round(float(v) * 100, 1) for k, v in b.pct_change().dropna().items()}


def study(daily, mcfg, synthetic=False):
    """The shipped rules against the rules before them, other exits, worse conditions and simply holding."""
    h = Hist(daily)
    c = S.costs(mcfg)
    f = {"fee_in": c["maker"] / 100, "fee_out": (c["taker"] + c["half_spread"] + c["slip"]) / 100, "i0": 370 if len(h.ix) > 800 else 100}
    sh, up, st = h.share(), h.btc_up(), ("shipped", LOSS, PROTECT)
    recent = h.ix[-1] - pd.Timedelta(days=432)
    keep = {}

    def one(name, share=sh, **kw):
        s, i = simulate(h, share, **{**f, **kw})
        keep[name] = s
        return {"name": name, "all": measure(s, i["invested"]), "years": years(s), "recent": measure(s[s.index >= recent], i["invested"][s.index >= recent]), "trades_per_month": round(i["trades"] / len(s) * 30, 1), **{k: i[k] for k in ("win_rate", "avg_win", "avg_loss", "trades")}}
    new = one("Now", gate=up, stop=st)
    old = one("Before (until Dec 31)", h.share(PAPER))
    exits = [one(n, gate=up, **kw) for n, kw in {"Sell everything at +10%": {"target": (10, 1.0)}, "Sell half at +10%": {"target": (10, .5)}, "Sell half at +20%": {"target": (20, .5)}, "Sell everything at +30%": {"target": (30, 1.0)}, "Sell half at +50%": {"target": (50, .5)}, "Stop that follows 10% behind": {"stop": ("trail", 10)}, "Stop that follows 15% behind": {"stop": ("trail", 15)}, "Stop that follows 25% behind": {"stop": ("trail", 25)}, "Stop 3 normal days' moves behind": {"stop": ("atr", 3)}, "No stop, only the trend exit": {}}.items()]
    parts = [one(n, **kw) for n, kw in {"Only bought while Bitcoin was falling": {"gate": 1 - up, "stop": st}, "Bitcoin ignored": {"stop": st}, "Bitcoin's 50-day average": {"gate": h.btc_up(50), "stop": st}, "Bitcoin's 150-day average": {"gate": h.btc_up(150), "stop": st}, "Bitcoin's 200-day average": {"gate": h.btc_up(200), "stop": st}, "The old nine trends": {"share": h.share(PAPER), "gate": up, "stop": st}, "Three coins": {"gate": up, "stop": st, "n_coins": 3}, "Ten coins": {"gate": up, "stop": st, "n_coins": 10}, "8% loss limit": {"gate": up, "stop": ("shipped", 8, PROTECT)}, "15% loss limit": {"gate": up, "stop": ("shipped", 15, PROTECT)}, "Protected after +20%": {"gate": up, "stop": ("shipped", LOSS, 20)},
             "Every order at the higher fee": {"gate": up, "stop": st, "fee_in": f["fee_out"]}, "Double all costs": {"gate": up, "stop": st, "fee_in": 2 * f["fee_in"], "fee_out": 2 * f["fee_out"]}, "One day late": {"gate": up, "stop": st, "late": 1}, "$90 account": {"gate": up, "stop": st, "start": 90}}.items()]
    b = h.C["BTC"].loc[keep["Now"].index].ffill()
    bench = {"BTC": {"all": measure(b), "years": years(b), "recent": measure(b[b.index >= recent])}}
    r = keep["Now"].pct_change().dropna().to_numpy()
    k = len(r) // 28
    blk = r[:k * 28].reshape(k, 28).sum(1)
    bs = blk[np.random.default_rng(0).integers(0, k, (4000, k))].mean(1) * 13 * 100
    roll = keep["Now"].pct_change(365).dropna()
    return {"version": VERSION, "synthetic": synthetic, "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "from": str(keep["Now"].index[0])[:10], "to": str(h.ix[-1])[:10], "recent_from": str(recent)[:10], "coins": len(h.cols), "costs": {"buy": f["fee_in"] * 100, "sell": round(f["fee_out"] * 100, 2)}, "now": new, "before": old, "exits": exits, "parts": parts, "benchmarks": bench,
            "yearly_range": [round(float(v), 1) for v in np.percentile(bs, [2.5, 97.5])], "dsr": lab.dsr(r, 250), "years_that_won": round(float((roll > 0).mean() * 100)) if len(roll) else None, "worst_12_months": round(float(roll.min() * 100), 1) if len(roll) else None}


def download(coin, ses):
    real = lab.ARCHIVE
    lab.ARCHIVE = real.replace("/15m/", "/1d/").replace("-15m-", "-1d-")
    try:
        d = lab.download(coin, ses, start=(2017, 8))
    finally:
        lab.ARCHIVE = real
    d.index = d.index.tz_convert(None).normalize()
    return d


def main():
    import requests
    ses, daily = requests.Session(), {}
    for c in dict.fromkeys(COINS):
        try:
            d = download(c, ses)
            gap = (d.index.to_series().diff() > pd.Timedelta(days=5)).cumsum()       # a ticker re-used after a collapse is a different coin
            for k, g in d.groupby(gap):
                if len(g) > 60:
                    daily[c + (f"#{k}" if k else "")] = g
        except Exception as e:
            print(c, "skipped", str(e)[:80], flush=True)
    print(len(daily), "price histories", flush=True)
    if "BTC" not in daily or len(daily) < 15:
        return 1
    rep = study(daily, settings.effective_mode(settings.load(), "crypto"))
    STATE.mkdir(exist_ok=True)
    (STATE / "trend_report.json").write_text(json.dumps(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
