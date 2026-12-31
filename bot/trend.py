"""Trend following, after Zarattini, Pagani & Barbon (2025), "Catching Crypto Trends". Buy only, no leverage, decided once a day.

For each coin, nine simple models (5 to 360 days). A model buys when the daily close is the highest of its period and sells when the close falls
below a stop that only moves up (the middle of the period's price channel). The coin's signal is the share of models that are in. Position size
shrinks when a coin is wild. Changes smaller than a fifth of the position are skipped to save fees.

The history study and the live bot both use `signals` and `targets`, so what is tested is what is traded."""
import json
import math
import sys
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import lab, settings, strategies as S

VERSION = "1"
LOOKBACKS = (5, 10, 20, 30, 60, 90, 150, 250, 360)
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


# ------------------------------------------------------------------ history
def simulate(px, sig, vol, adv, n_coins, vol_target, fee_in, fee_out, start=1000.0, band=BAND, min_order=0.0, min_vol=5e6, only=None, every=1):
    """Day by day with real cash. Decided at a close, traded at that price plus costs (crypto trades around the clock)."""
    cols = list(px.columns)
    P, V = px.ffill().to_numpy(), px.notna().to_numpy()
    cash, q, eq, fees, n_tr, inv = start, np.zeros(len(cols)), [], 0.0, 0, []
    cost_basis, wins, losses = np.zeros(len(cols)), [], []
    for d in range(len(px)):
        p = P[d]
        val = np.where(q > 0, q * np.nan_to_num(p), 0.0)
        tot = cash + val.sum()
        if d % every == 0:
            a = adv.iloc[d].where(V[d])
            a = a[a >= min_vol] if only is None else a[only].dropna()
            w = targets(sig.iloc[d], vol.iloc[d], a, n_coins, vol_target)
            want = np.array([w.get(k, 0.0) for k in cols]) * tot
        else:
            want = val.copy()
        order = np.argsort(want - val)                              # sell first
        for j in order:
            dv = want[j] - val[j]
            if val[j] > 0 and want[j] > 0 and abs(dv) < band * val[j]:
                continue
            if abs(dv) < max(min_order, 1e-9) and not (want[j] == 0 and val[j] > 0):
                continue
            if dv < 0:
                f = -dv / val[j]
                got = -dv * (1 - fee_out)
                (wins if got > cost_basis[j] * f else losses).append(got / (cost_basis[j] * f) - 1 if cost_basis[j] else 0)
                cost_basis[j] *= 1 - f
                q[j] *= 1 - f
                cash += got; fees += -dv * fee_out; n_tr += 1
            else:
                usd = min(dv, cash / (1 + fee_in))
                if usd < max(min_order, 1e-6) or not p[j] > 0:
                    continue
                q[j] += usd / p[j]
                cash -= usd * (1 + fee_in); cost_basis[j] += usd * (1 + fee_in); fees += usd * fee_in; n_tr += 1
        val = np.where(q > 0, q * np.nan_to_num(p), 0.0)
        eq.append(cash + val.sum()); inv.append(val.sum() / max(eq[-1], 1e-9))
        # a coin whose data ends (delisted) is lost at its last price minus half
        if d + 1 < len(px):
            gone = (q > 0) & ~V[d + 1:min(d + 8, len(px))].any(axis=0)
            if gone.any():
                cash += (val[gone] * 0.5).sum(); q[gone] = 0; cost_basis[gone] = 0
    s = pd.Series(eq, px.index)
    return s, {"fees_pct": round(fees / start * 100, 1), "trades": n_tr, "invested": pd.Series(inv, px.index), "win_rate": round(len(wins) / max(1, len(wins) + len(losses)) * 100), "avg_win": round(float(np.mean(wins)) * 100, 1) if wins else 0, "avg_loss": round(float(np.mean(losses)) * 100, 1) if losses else 0}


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
    """daily: {coin: DataFrame with close, volume (coins)}"""
    px = pd.DataFrame({k: d["close"] for k, d in daily.items()}).sort_index()
    px = px.reindex(pd.date_range(px.index[0], px.index[-1], freq="D"))
    adv = pd.DataFrame({k: d["close"] * d["volume"] for k, d in daily.items()}).reindex(px.index).rolling(30, min_periods=20).median()
    sig = pd.DataFrame({k: signals(px[k].dropna())[0] for k in px}).reindex(px.index).fillna(0)
    vol = pd.DataFrame({k: volatility(px[k].dropna()) for k in px}).reindex(px.index)
    c = S.costs(mcfg)
    fin, fout = c["maker"] / 100, (c["taker"] + c["half_spread"] + c["slip"]) / 100
    d0 = px.index[370] if len(px) > 800 else px.index[60]
    cut = lambda x: x[x.index >= d0]
    A = tuple(map(cut, (px, sig, vol, adv)))
    recent = px.index[-1] - pd.Timedelta(days=432)                  # the same last 14 months that every day-trading idea failed
    rows = []

    def add(name, group, s, i):
        rows.append({"name": name, "group": group, "all": measure(s, i["invested"]), "years": years(s), "recent": measure(s[s.index >= recent], i["invested"][s.index >= recent]), "trades_per_month": round(i["trades"] / len(s) * 30, 1), **{k: i[k] for k in ("win_rate", "avg_win", "avg_loss", "trades")}, "_s": s})
    for name, kw in {"BTC only": dict(n_coins=1, only=["BTC"]), "BTC and ETH": dict(n_coins=2, only=["BTC", "ETH"]), "5 most traded coins": dict(n_coins=5), "10 most traded coins": dict(n_coins=10), "20 most traded coins": dict(n_coins=20)}.items():
        for vt in (.25, .5, None):
            s, i = simulate(*A, vol_target=vt, fee_in=fin, fee_out=fout, **kw)
            add(f"{name}, " + (f"{vt:.0%} volatility target" if vt else "full size"), "paper", s, i)
    # the simpler rule from Han, Kang & Ryu: own it while it is above its price 28 days ago, look every 5 days
    mom = (px > px.shift(28)).astype(float)
    for name, kw in {"BTC only": dict(n_coins=1, only=["BTC"]), "BTC and ETH": dict(n_coins=2, only=["BTC", "ETH"]), "5 most traded coins": dict(n_coins=5), "10 most traded coins": dict(n_coins=10)}.items():
        for e in (1, 5):
            s, i = simulate(A[0], cut(mom), A[2], A[3], vol_target=None, fee_in=fin, fee_out=fout, every=e, **kw)
            add(f"28-day rule, {name}, every {e} day{'s' if e > 1 else ''}", "28-day", s, i)
    bench = {}
    for k in ("BTC", "ETH"):
        if k in px:
            b = cut(px[k]).dropna()
            bench[k] = {"all": measure(b), "years": years(b), "recent": measure(b[b.index >= recent])}
    # does it survive? the shipped settings under worse conditions, and with a small account that can't place tiny orders
    base = dict(n_coins=DEFAULTS["coins"], vol_target=DEFAULTS["vol_target"])
    stress = {}
    for name, kw in {"as shipped": {}, "all instant orders": {"fee_in": fout}, "double all costs": {"fee_in": fin * 2, "fee_out": fout * 2}, "no costs": {"fee_in": 0, "fee_out": 0}, "$90 account, $10 smallest order": {"start": 90, "min_order": 10}, "$90 account, $5 smallest order": {"start": 90, "min_order": 5}, "$1000 account, $10 smallest order": {"start": 1000, "min_order": 10}, "one day late": {"late": 1}}.items():
        late = kw.pop("late", 0)
        B = (A[0], A[1].shift(late).fillna(0), A[2], A[3]) if late else A
        s, i = simulate(*B, **{**base, "fee_in": fin, "fee_out": fout, **kw})
        stress[name] = {**measure(s), "recent": measure(s[s.index >= recent])["return"]}
    for k in LOOKBACKS:                                             # each span alone, to see whether the result hangs on one lucky setting
        sg = pd.DataFrame({z: signals(px[z].dropna(), (k,))[0] for z in px}).reindex(px.index).fillna(0)
        s, i = simulate(A[0], cut(sg), A[2], A[3], **base, fee_in=fin, fee_out=fout)
        stress[f"{k}-day model alone"] = {**measure(s), "recent": measure(s[s.index >= recent])["return"]}
    ship = next(r for r in rows if r["name"] == "5 most traded coins, 50% volatility target")
    r = ship["_s"].pct_change().dropna()
    wk = r.groupby(lab.week_of(r.index.tz_localize("UTC") if r.index.tz is None else r.index)).sum().to_numpy()
    bs = wk[np.random.default_rng(0).integers(0, len(wk), (4000, len(wk)))].mean(1) * 52 * 100
    roll = ship["_s"].pct_change(365).dropna()
    rep = {"version": VERSION, "synthetic": synthetic, "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "from": str(A[0].index[0])[:10], "to": str(px.index[-1])[:10], "recent_from": str(recent)[:10], "coins": len(px.columns), "costs": {"buy": fin * 100, "sell": round(fout * 100, 2)},
           "ship": ship["name"], "yearly_range": [round(float(v), 1) for v in np.percentile(bs, [2.5, 97.5])], "chance_positive": round(float((bs > 0).mean() * 100), 1), "dsr": lab.dsr(r.to_numpy(), len(rows)), "years_that_won": round(float((roll > 0).mean() * 100)) if len(roll) else None, "worst_12_months": round(float(roll.min() * 100), 1) if len(roll) else None,
           "benchmarks": bench, "stress": stress, "curve": [[str(k)[:10], round(float(v), 1)] for k, v in ship["_s"].iloc[::7].items()], "btc_curve": [round(float(v), 4) for v in (A[0]["BTC"].ffill() / A[0]["BTC"].dropna().iloc[0]).iloc[::7]] if "BTC" in px else []}
    for x in rows:
        x.pop("_s")
    rep["rows"] = rows
    return rep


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
    import io, zipfile, requests
    ses = requests.Session()
    real, keep = lab.ARCHIVE, {"1d": [], "4h": []}
    for iv in keep:
        lab.ARCHIVE = real.replace("/15m/", f"/{iv}/").replace("-15m-", f"-{iv}-")
        for c in dict.fromkeys(COINS):
            try:
                d = lab.download(c, ses, start=(2017, 8))[["open", "high", "low", "close", "volume"]]
                d.insert(0, "coin", c)
                keep[iv].append(d)
            except Exception as e:
                print(c, iv, "skipped", str(e)[:80], flush=True)
        STATE.mkdir(exist_ok=True)
        pd.concat(keep[iv]).to_csv(STATE / f"px_{iv}.csv.gz", float_format="%.8g")
    fr = []
    for c in ("BTC", "ETH", "SOL"):
        for y in range(2020, 2027):
            for m in range(1, 13):
                try:
                    r = ses.get(f"https://data.binance.vision/data/futures/um/monthly/fundingRate/{c}USDT/{c}USDT-fundingRate-{y}-{m:02d}.zip", timeout=30)
                    if r.status_code == 200:
                        z = zipfile.ZipFile(io.BytesIO(r.content))
                        d = pd.read_csv(z.open(z.namelist()[0])); d["coin"] = c; fr.append(d)
                except Exception as e:
                    print(c, y, m, e)
    if fr:
        pd.concat(fr).to_csv(STATE / "funding.csv.gz", index=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
