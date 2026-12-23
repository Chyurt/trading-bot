"""The big study: entries, exits, fees, profit locks, filters and slower strategies, on real prices since 2021. Writes state/deep_report.json.

Rules that keep it honest: choices are made on the first 80% of history (train 60% + validation 20%), the last 20% only grades them; every
combination tried is counted and used to discount the result; confidence ranges resample whole weeks; and a walk-forward run picks the best
setup each half-year using only earlier data."""
import json
import math
import sys
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import exits as X, lab, settings, strategies as S

STATE = settings.ROOT / "state"
VERSION = "2"
SLS, TPS = [.5, .75, 1, 1.25, 1.5, 2, 2.5, 3], [.75, 1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]
H = {"15m": 96, "1h": 96, "4h": 60, "1d": 40}
CAP = 25000                                       # most trades per strategy and timeframe (evenly thinned) to keep the run short


def old_signals(f, g):
    """The two strategies that made most of the first version's trades, rebuilt on candles."""
    r4, r16 = (g.close / g.close.shift(4) - 1) * 100, (g.close / g.close.shift(16) - 1) * 100
    btc16 = f["ret48"] * 0
    return {"old_momentum": ((r4 >= .5) & (S._ema(g.close, 9) > S._ema(g.close, 21)) & (g.close > S._ema(g.close, 21)) & f.rsi.between(52, 78) & (f.rvol > 1)).to_numpy(),
            "old_relative_strength": ((r16 > .5) & (r16 - btc16 >= 1.5) & (f.rs4 > 0) & (g.close > S._ema(g.close, 21)) & (f.rsi < 75)).to_numpy()}


def collect(hist, tf, how, cost_of, cache):
    """{strategy: paths + when, coin, regime, features} for one timeframe and way of entering."""
    m = S.TIMEFRAMES.get(tf, 1440)
    btc = lab.resample(hist["BTC"], m)
    parts = {}
    for coin, d in hist.items():
        key = (tf, coin)
        if key not in cache:
            cache[key] = []
            for g in lab.segments(lab.resample(d, m), m):
                f = S.features(g, btc)
                reg = S.regime_series(f)
                sig = {n: np.logical_or.reduce([S.signal(n, p, f, reg) for p in sp["params"]]) for n, sp in S.STRATEGIES.items()}
                if tf == "15m":
                    sig.update(old_signals(f, g))
                cache[key].append((g, f, reg, sig))
        for g, f, reg, sig in cache[key]:
            o = tuple(g[k].to_numpy(float) for k in ("open", "high", "low", "close"))
            atr = f["atr"].to_numpy()
            for n, s in sig.items():
                idx, last = [], -99
                for i in np.flatnonzero(s):
                    if i >= S.MIN_BARS and i - last >= 8:            # one signal per move, not one per candle
                        idx.append(i); last = i
                e = X.enter(o, idx, atr, how, cost_of(coin), H[tf])
                if e:
                    i = e["i"]
                    e.update(t=g.index[i].to_numpy(), te=g.index[np.minimum(e["e"] + H[tf], len(g) - 1)].to_numpy(), reg=reg[i], coin=np.array([coin] * len(i)), n_sig=np.full(len(i), len(idx) / len(i)),
                             x=f.iloc[i][S.ML_FEATURES].to_numpy(np.float32))
                    parts.setdefault(n, []).append(e)
    out = {}
    for n, p in parts.items():
        a = X.merge(p)
        o = np.argsort(a["t"], kind="stable")
        if len(o) > CAP:
            o = o[np.linspace(0, len(o) - 1, CAP).astype(int)]
        out[n] = {k: v[o] for k, v in a.items()}
    return out


def frame(P, r):
    return pd.DataFrame({"t": pd.to_datetime(P["t"], utc=True), "te": pd.to_datetime(P["te"], utc=True), "net": r["net"], "gross": r["gross"], "fees": r["fees"], "risk_pct": r["risk"], "why": r["why"], "bars": r["bars"], "regime": P["reg"], "coin": P["coin"], "mfe": r["mfe"], "mae": r["mae"]})


def brief(d, full=False):
    """Headline numbers of a set of trades."""
    if d is None or len(d) < 10:
        return {"trades": 0 if d is None else len(d)}
    n = d.net.to_numpy()
    w, l = n[n > 0], n[n <= 0]
    out = {"trades": len(n), "net": round(float(n.mean()), 3), "gross": round(float(d.gross.mean()), 3), "fees": round(float(d.fees.mean()), 2), "win": round(float((n > 0).mean() * 100), 1), "avg_win": round(float(w.mean()), 2) if len(w) else 0,
           "avg_loss": round(float(l.mean()), 2) if len(l) else 0, "pf": round(float(w.sum() / -l.sum()), 2) if len(l) and l.sum() else None}
    if full:
        s = lab.portfolio(d)
        day = d.groupby(d.t.dt.floor("D")).net.sum()
        run = best = 0
        for x in n:
            run = run + 1 if x <= 0 else 0
            best = max(best, run)
        out.update(ci=lab.boot_ci(n, lab.week_of(d.t)), max_dd=round(float((s / s.cummax().clip(lower=1) - 1).min() * 100), 1), account=round(float((s.iloc[-1] - 1) * 100), 1), good_days=round(float((day > 0).mean() * 100)), losing_streak=best, bars=round(float(d.bars.mean()), 1))
        r = s.pct_change().dropna()
        out["sharpe"] = round(float(r.mean() / r.std() * math.sqrt(365)), 2) if len(r) > 20 and r.std() > 0 else None
    return out


def study(hist, mcfg, log=print, synthetic=False, tfs=("15m", "1h", "4h", "1d")):
    t0 = time.time()
    c0 = S.costs(mcfg)
    cost_of = lambda coin: dict(c0, half_spread=.02 if coin in lab.MAJORS else .06)
    C = dict(c0, half_spread=.05)
    a, b = min(d.index[0] for d in hist.values()), max(d.index[-1] for d in hist.values())
    tv, tt = a + (b - a) * .6, a + (b - a) * .8
    emb = pd.Timedelta(days=5)
    pre = lambda d: d[(d.te < tv - emb) | ((d.t >= tv) & (d.te < tt - emb))]
    tr_, va_, te_ = (lambda d: d[d.te < tv - emb]), (lambda d: d[(d.t >= tv) & (d.te < tt - emb)]), (lambda d: d[d.t >= tt])
    rep = {"version": VERSION, "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "synthetic": synthetic, "coins": sorted(hist), "from": str(a)[:10], "to": str(b)[:10], "test_from": str(tt)[:10], "costs": c0}
    cache, trials = {}, 0
    P = {tf: collect(hist, tf, "maker", cost_of, cache) for tf in tfs}
    log(f"entries ready ({time.time() - t0:.0f}s)")
    pool = lambda tf: X.merge([{k: v for k, v in p.items()} for p in P[tf].values()])
    run = lambda p, cf: frame(p, X.run(p, cf, C))

    # 1. the control: 6% target, 2% stop, same signals
    base = {"sl": 2, "tp": 6}
    A = pool("15m")
    rep["control_6_2"] = {tf: {"all_years": brief(run(pool(tf), base), True), "final_test": brief(te_(run(pool(tf), base)), True)} for tf in tfs}
    d = run(A, base)
    be_win = lambda sl, tp: round((sl + C["taker"] + .1 + C["maker"]) / (sl + tp) * 100, 1)
    rep["reach"] = [{"level": v, "pct": round(float(((X.run(A, {"sl": 2, "tp": v}, C)["why"]) == 1).mean() * 100), 1), "needed": be_win(2, v)} for v in (.25, .5, .75, 1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10)]
    rep["losers_that_were_up"] = {"half_pct": round(float((d[d.net < 0].mfe >= .5).mean() * 100)), "past_break_even": round(float((d[d.net < 0].mfe >= 1.35).mean() * 100)), "never_up_half_pct": round(float((d[d.net < 0].mfe < .5).mean() * 100))}
    log(f"control done ({time.time() - t0:.0f}s)")

    # 2. stop x target grid, every timeframe
    rep["matrix"] = {}
    for tf in tfs:
        p, cells = pool(tf), []
        for sl in SLS:
            for tp in TPS:
                x = run(p, {"sl": sl, "tp": tp}); trials += 1
                cells.append({"sl": sl, "tp": tp, "train": round(float(tr_(x).net.mean()), 3), "val": round(float(va_(x).net.mean()), 3), "test": round(float(te_(x).net.mean()), 3), "gross": round(float(x.gross.mean()), 3), "win": round(float((x.net > 0).mean() * 100), 1), "pf": brief(x).get("pf"), "bars": round(float(x.bars.mean()), 1)})
        rep["matrix"][tf] = cells
    log(f"grid done ({time.time() - t0:.0f}s)")

    # 3. five ways to buy and sell
    rep["execution"] = []
    for name, how, mk in (("A. instant buy, instant sell", "market", 0), ("B. waiting buy, instant sell", "maker", 0), ("C. waiting buy, waiting target, instant stop", "maker", 1), ("D. wait one candle, then pay up", "adaptive", 1), ("E. wait for a dip of half a normal swing", "pullback", 1),
                          ("wait for the next candle to confirm", "confirm", 1), ("one candle late", "late1", 0), ("two candles late", "late2", 0)):
        for tf in ("15m", "4h"):
            q = P[tf] if how == "maker" else collect(hist, tf, how, cost_of, cache)
            q = X.merge(list(q.values()))
            x = run(q, {"sl_atr": 2, "tp_r": 2.5, "maker_tp": mk}); trials += 1
            rep["execution"].append({"name": name, "tf": tf, "filled": round(100 / float(q["n_sig"].mean())), "train_val": round(float(pre(x).net.mean()), 3), **{"test_" + k: v for k, v in brief(te_(x)).items()}})
    log(f"execution done ({time.time() - t0:.0f}s)")

    # 4. exits: every strategy and timeframe against a menu, chosen on the first 80%, graded on the rest
    menu = {"6% target / 2% stop (control)": base}
    for k in (.75, 1, 1.25, 1.5, 2, 2.5, 3):
        menu[f"stop {k} swings, target 2.5x"] = {"sl_atr": k, "tp_r": 2.5, "maker_tp": 1}
    std = {"sl_atr": 2.5, "tp_r": 3, "maker_tp": 1}
    menu.update({"wide stop, trailing exit": {"sl_atr": 2.5, "trail": 3}, "very wide trailing exit": {"sl_atr": 3.5, "trail": 5}, "profit lock": {**std, "ladder": X.LADDER}, "profit lock on 6/2": {**base, "ladder": X.LADDER}, "sell in parts": {"sl_atr": 2.5, "partial": X.PARTIAL, "trail": 3, "trail_after": 1.5},
                 "early exit when broken": {**std, "cut": 1}, "early exit on 6/2": {**base, "cut": 1}, "exit if stalled": {**std, "stall": 12}, "trail after +2% net": {"sl_atr": 2.5, "trail": 2.5, "trail_after": 2}})
    rows, exit_tab = [], {}
    store = {}
    for tf in tfs:
        for n, p in P[tf].items():
            for ex, cf in menu.items():
                x = run(p, cf); trials += 1
                store[(n, tf, ex)] = x
                exit_tab.setdefault((tf, ex), []).append(x)
    rep["exits"] = [{"tf": tf, "exit": ex, "train_val": round(float(pre(x).net.mean()), 3), **{"test_" + k: v for k, v in brief(te_(x)).items()}} for (tf, ex), xs in exit_tab.items() for x in [pd.concat(xs)]]
    daily = lambda d: (lambda s: s.pct_change().dropna().to_numpy() if s is not None and len(s) > 40 else np.zeros(0))(lab.portfolio(d))
    for n in {k[0] for k in store}:
        c = [(k, x) for k, x in store.items() if k[0] == n and len(tr_(x)) >= 60 and len(va_(x)) >= 25]
        if c:
            k, x = max(c, key=lambda kx: min(tr_(kx[1]).net.mean(), va_(kx[1]).net.mean()))
            rows.append({"strategy": n, "tf": k[1], "exit": k[2], "train": brief(tr_(x)), "val": brief(va_(x)), "test": brief(te_(x), True), "control_test": brief(te_(store[(n, k[1], "6% target / 2% stop (control)")])), "_d": te_(x)})
    log(f"exits done ({time.time() - t0:.0f}s)")

    # 5. buying what has already run: does being stretched hurt?
    x0 = store_all = run(A, std)
    fx = pd.DataFrame(A["x"], columns=S.ML_FEATURES)
    rep["stretch"] = {}
    for k in ("vwap_dev", "z48", "rsi", "ret4", "rvol", "btc_ret12", "eff"):
        q = pd.qcut(fx[k], 5, labels=False, duplicates="drop")
        ispre = store_all.t < tt - emb
        rep["stretch"][k] = [{"group": int(g) + 1, "from": round(float(fx[k][q == g].min()), 2), "earlier": round(float(x0.net[(q == g).to_numpy() & ispre.to_numpy()].mean()), 3), "test": round(float(x0.net[(q == g).to_numpy() & (store_all.t >= tt).to_numpy()].mean()), 3)} for g in sorted(q.dropna().unique())]
    # 6. buying the same coin again soon after a stop-loss
    z = store_all.sort_values(["coin", "t"]).copy()
    # Only a stop that had ALREADY happened when the new signal came counts. (Comparing with the previous signal alone would peek ahead:
    # overlapping trades share the same price path.)
    z["end"] = z.t + pd.to_timedelta((z.bars + 1) * 15, unit="min")
    z["pl"], z["gap"] = -1, np.nan
    for coin, g in z.groupby("coin"):
        st = np.sort(g.end[g.why == 0].astype("int64").to_numpy())
        k = np.searchsorted(st, g.t.astype("int64").to_numpy(), side="right") - 1
        z.loc[g.index, "gap"] = np.where(k >= 0, (g.t.astype("int64").to_numpy() - st[np.maximum(k, 0)]) / (3.6e12 if st.size and st.max() > 1e17 else 3.6e9), np.inf)
    z["pl"] = np.where(np.isfinite(z.gap), 0, -1)
    gap = z.gap
    rep["reentry"] = {k: brief(z[m]) for k, m in {"within_1h_of_a_stop": gap < 1, "1_to_6h": (gap >= 1) & (gap < 6), "6_to_24h": (gap >= 6) & (gap < 24), "over_24h_or_never": gap >= 24}.items()}

    # 7. slow trend-holding: own strong coins while the market is rising, check once a day
    rep["slow"], slow_best = slow(hist, C, tv, tt)
    trials += len(rep["slow"])

    # 8. machine learning failure filter on the standard exit
    tab = pd.concat([frame(p, X.run(p, std, C)).assign(**{k: p["x"][:, i] for i, k in enumerate(S.ML_FEATURES)}, **{"is_" + m: float(m == n) for m in S.STRATEGIES}) for tf in ("1h", "4h") if tf in P for n, p in P[tf].items() if n in S.STRATEGIES], ignore_index=True)
    try:
        ml, _ = lab.ml_study(tab, tv, tt)
        ml["features"] = ablate(tab, tv, tt)
    except Exception as e:
        ml = {"note": f"{type(e).__name__}: {str(e)[:120]}"}
    rep["ml"] = ml
    log(f"machine learning done ({time.time() - t0:.0f}s)")

    # 9. walk-forward: each half-year trade whatever was best before it
    cuts = pd.date_range(a + (b - a) * .25, b, freq="182D")
    wf, stitched = [], []
    for u, v in zip(cuts[:-1], cuts[1:]):
        past = {k: x[x.te < u - emb] for k, x in store.items()}
        ok = {k: x.net.mean() for k, x in past.items() if len(x) >= 80}
        if ok:
            k = max(ok, key=ok.get)
            y = store[k][(store[k].t >= u) & (store[k].t < v)]
            stitched.append(y)
            wf.append({"from": str(u)[:10], "chosen": " / ".join(k), "looked_like": round(float(ok[k]), 3), "then_made": round(float(y.net.mean()), 3) if len(y) else None, "trades": len(y)})
    rep["walk_forward"] = {"steps": wf, "total": brief(pd.concat(stitched), True) if stitched else None}

    # verdicts
    for r in rows:
        d_, t_ = r.pop("_d"), r["test"]
        r["dsr"] = lab.dsr(daily(d_), trials) if len(d_) > 30 else None
        p = P[r["tf"]][r["strategy"]]
        cf = menu[r["exit"]]
        r["stress"] = {k: round(float(te_(frame(p, X.run(p, cf, cc))).net.mean()), 3) for k, cc in {"2x slippage": dict(C, slip=C["slip"] * 2), "3x slippage": dict(C, slip=C["slip"] * 3), "fees +25%": dict(C, maker=C["maker"] * 1.25, taker=C["taker"] * 1.25), "4x spread": dict(C, half_spread=C["half_spread"] * 4), "no fees at all": dict(C, maker=0, taker=0)}.items()}
        r["passed"] = bool((r["train"].get("net") or -1) > 0 and (r["val"].get("net") or -1) > 0 and (t_.get("net") or -1) > 0 and t_.get("trades", 0) >= 50 and t_.get("ci") and t_["ci"][0] > 0 and (t_.get("pf") or 0) >= 1.3 and (r["dsr"] or 0) >= .9 and r["stress"]["2x slippage"] > 0)
    rows.sort(key=lambda r: -(r["test"].get("net") or -99))
    rep.update(strategies=rows, trials=trials, passed=[f"{r['strategy']} {r['tf']} {r['exit']}" for r in rows if r["passed"]] + ([slow_best["name"]] if slow_best and slow_best["passed"] else []), seconds=round(time.time() - t0))
    return rep


def slow(hist, C, tv, tt):
    """Daily check. Hold up to 5 of the strongest coins that are above their own average, only while Bitcoin is above its average. Trades pay
    waiting-order fees to buy and instant fees to sell. Coins that later died are included."""
    px = pd.DataFrame({c: d.close.resample("1D").last() for c, d in hist.items()})
    vol = pd.DataFrame({c: (d.close * d.volume).resample("1D").sum() for c, d in hist.items()}).rolling(30).mean()
    r = px.pct_change(fill_method=None).fillna(0).clip(-.95, 3)
    btc = px["BTC"]
    fee_in, fee_out = (C["maker"]) / 100, (C["taker"] + C["half_spread"] + C["slip"]) / 100
    out, best = [], None
    for n in (20, 50, 100):
        for top in (1, 3, 5):
            for every in (1, 7):
                sc = (px / px.shift(n) - 1).where((px > px.rolling(n).mean()) & (vol > 5e6))
                want = (sc.rank(axis=1, ascending=False) <= top).astype(float)
                want = want.div(want.sum(axis=1).clip(lower=top), axis=0).where(btc > btc.rolling(n).mean(), 0.0)
                if every > 1:
                    want = want[np.arange(len(want)) % every == 0].reindex(want.index).ffill().fillna(0)
                w = want.shift(1).fillna(0)                       # decided at yesterday's close, held today
                ch = w.diff().fillna(w)
                net = (w * r).sum(axis=1) - ch.clip(lower=0).sum(axis=1) * fee_in + ch.clip(upper=0).sum(axis=1) * fee_out
                def m(x):
                    if len(x) < 60:
                        return None
                    e = (1 + x).cumprod()
                    wk = x.groupby(lab.week_of(x.index)).sum().to_numpy()
                    bs = wk[np.random.default_rng(1).integers(0, len(wk), (2000, len(wk)))].mean(1) * 52 * 100
                    return {"return": round(float((e.iloc[-1] - 1) * 100), 1), "max_dd": round(float((e / e.cummax() - 1).min() * 100), 1), "sharpe": round(float(x.mean() / x.std() * math.sqrt(365)), 2) if x.std() > 0 else 0, "yearly_range": [round(float(v)) for v in np.percentile(bs, [2.5, 97.5])], "in_market": None}
                row = {"name": f"hold top {top}, {n}-day trend, checked {'daily' if every == 1 else 'weekly'}", "n": n, "top": top, "every": every, "train": m(net[net.index < tv].iloc[n:]), "val": m(net[(net.index >= tv) & (net.index < tt)]), "test": m(net[net.index >= tt]), "trades_per_month": round(float(ch.abs().sum(axis=1).sum() * top / 2 / len(ch) * 30), 1), "invested_test": round(float(w[w.index >= tt].sum(axis=1).mean() * 100))}
                row["dsr"] = None
                out.append((row, net))
    if out:
        row, net = max(out, key=lambda x: min(x[0]["train"]["sharpe"], x[0]["val"]["sharpe"]) if x[0]["train"] and x[0]["val"] else -9)
        row["chosen"] = True
        row["dsr"] = lab.dsr(net[net.index >= tt].to_numpy(), len(out))
        T = row["test"]
        row["passed"] = bool(T and T["return"] > 0 and T["yearly_range"][0] > 0 and (row["dsr"] or 0) >= .9)
        best = row
    return [r for r, _ in out], best


def ablate(tab, tv, tt):
    """Which facts help? How much worse the model gets on unseen (validation) trades when one fact is scrambled."""
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    emb = pd.Timedelta(days=5)
    tr, va = tab[tab.te < tv - emb], tab[(tab.t >= tv) & (tab.te < tt - emb)]
    X_, y = lambda d: d[S.ML_FEATURES].astype(float).fillna(0), lambda d: (d.net > 0).astype(int)
    m = make_pipeline(StandardScaler(), LogisticRegression(C=.05, max_iter=500)).fit(X_(tr), y(tr))
    sc, lr = m.steps[0][1], m.steps[1][1]
    p_ = m.predict_proba(X_(va))[:, 1]
    (STATE / "arena_model.json").write_text(json.dumps({"cols": S.ML_FEATURES, "coef": lr.coef_[0].tolist(), "b": float(lr.intercept_[0]), "mean": sc.mean_.tolist(), "scale": sc.scale_.tolist(), "cut": float(np.quantile(p_, .7))}))
    base, rs, out = roc_auc_score(y(va), m.predict_proba(X_(va))[:, 1]), np.random.default_rng(0), []
    for k in S.ML_FEATURES:
        z = X_(va).copy()
        z[k] = rs.permutation(z[k].to_numpy())
        out.append({"feature": k, "helps": round(float(base - roc_auc_score(y(va), m.predict_proba(z)[:, 1])), 4)})
    return sorted(out, key=lambda r: -r["helps"])


def main():
    import requests
    mc = settings.effective_mode(settings.load(), "crypto")
    ses, hist = requests.Session(), {}
    for c in lab.COINS:
        try:
            hist[c] = lab.download(c, ses)
            print(c, len(hist[c]), flush=True)
        except Exception as e:
            print(c, "skipped", str(e)[:80], flush=True)
    if "BTC" not in hist or len(hist) < 6:
        return 1
    rep = study(hist, mc, log=lambda *a: print(*a, flush=True))
    old = STATE / "deep_report.json"
    rep["final_test_opened"] = (json.loads(old.read_text()).get("final_test_opened", 1) if old.exists() else 1) + 1       # the lab opened it once already
    old.write_text(json.dumps(rep, default=str))
    print("passed:", rep["passed"] or "none", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
