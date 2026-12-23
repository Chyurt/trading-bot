"""Research lab: tests every strategy on years of real exchange history and grades it honestly.

Run from GitHub (Actions > Trading bot > Run workflow > action = backtest) or the dashboard's Quant tab.
Writes state/lab_report.json. A strategy can only trade the practice or real account if it passes here or proves itself
forward in the shadow book.

Safeguards
  * Data: Binance's public archive of real 15-minute spot candles (USDT pairs), 2021 to now, including coins that later
    collapsed or were delisted (LUNA, FTT, ...). It is NOT Kraken data: fees and spreads are Kraken's, prices are Binance's.
  * Time split 60% train / 20% validation / 20% final test, with a gap (embargo) between them.
  * Strategy versions are chosen on train + validation only. The final test is used once per run to grade the winners, and
    the report counts how many times it has been opened.
  * Confidence intervals resample whole WEEKS, because trades that happen together are not independent evidence.
  * The Deflated Sharpe Ratio discounts for every parameter set tried.
"""
import io
import json
import math
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import settings, strategies as S

STATE = settings.ROOT / "state"
COINS = ["BTC", "ETH", "SOL", "XRP", "ADA", "DOGE", "AVAX", "LINK", "DOT", "LTC", "BCH", "ATOM", "NEAR", "UNI", "AAVE", "XLM", "ALGO", "FIL",
         "TRX", "ETC", "FET", "GRT", "SAND", "INJ",
         "LUNA", "FTT", "WAVES", "OMG", "XMR", "SRM"]                # second row: collapsed or delisted, to limit survivorship bias
MAJORS = {"BTC", "ETH", "SOL", "XRP"}
START = (2021, 1)
ARCHIVE = "https://data.binance.vision/data/spot/monthly/klines/{s}/15m/{s}-15m-{y}-{m:02d}.zip"
SPLIT = (0.60, 0.80)
RISK_PCT, MAX_OPEN = 0.25, 4


# ------------------------------------------------------------------ data
def parse_klines(raw):
    """One Binance monthly file (csv bytes) -> candles. Times are milliseconds, or microseconds from 2025 onwards."""
    d = pd.read_csv(io.BytesIO(raw), header=None, usecols=range(6), names=["t", "open", "high", "low", "close", "volume"], dtype=str)
    d = d[d.t.str.isdigit()].astype(float)
    t = d.t.to_numpy()
    d.index = pd.to_datetime(np.where(t > 1e14, t / 1e6, t / 1e3), unit="s", utc=True)
    return d[["open", "high", "low", "close", "volume"]]


def download(coin, session, start=START):
    now = datetime.now(timezone.utc)
    months, y, m = [], *start
    while (y, m) < (now.year, now.month):
        months.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)

    def one(ym):
        for k in range(3):
            try:
                r = session.get(ARCHIVE.format(s=coin + "USDT", y=ym[0], m=ym[1]), timeout=40)
                if r.status_code == 404:
                    return None
                r.raise_for_status()
                z = zipfile.ZipFile(io.BytesIO(r.content))
                return parse_klines(z.read(z.namelist()[0]))
            except Exception as e:
                err = e
                time.sleep(1 + k)
        raise RuntimeError(f"{coin} {ym}: {err}")
    with ThreadPoolExecutor(8) as ex:
        parts = [p for p in ex.map(one, months) if p is not None]
    if not parts:
        raise RuntimeError("no files")
    d = pd.concat(parts).sort_index()
    return d[~d.index.duplicated()]


def resample(d, minutes):
    if minutes == 15:
        return d
    a = d.resample(f"{minutes}min", label="left", closed="left").agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    return a.dropna()


def segments(d, minutes):
    """Split at long gaps (outages, delistings, a ticker re-used for a new coin) so no trade ever spans one."""
    gap = d.index.to_series().diff() > pd.Timedelta(minutes=max(minutes * 3, 24 * 60))
    return [g for _, g in d.groupby(gap.cumsum()) if len(g) > S.MIN_BARS * 2]


# ------------------------------------------------------------------ generating trades
def trades_for(name, k, p, frames, cost_of, entry="maker", tag="", **kw):
    """All trades of one parameter set over every coin. One open position per coin at a time."""
    rows = []
    for coin, segs in frames.items():
        cost = cost_of(coin)
        for sg in segs:
            f, reg, (o, h, l, c), atr, idx = sg["f"], sg["reg"], sg["ohlc"], sg["atr"], sg["idx"]
            busy = -1
            for i in np.flatnonzero(sg["sig"][(name, k)]):
                if i < S.MIN_BARS or i <= busy:
                    continue
                t = S.simulate(o, h, l, c, i, atr[i], p, cost, entry, **kw)
                if t is None:
                    continue
                busy = t["x"]
                t.update(coin=coin, t=idx[i], te=idx[t["x"]], regime=reg[i], i=int(i), seg=sg["id"])
                rows.append(t)
    return pd.DataFrame(rows)


def prepare(hist, minutes):
    btc = resample(hist["BTC"], minutes)
    out = {}
    for coin, d in hist.items():
        segs = []
        for q, g in enumerate(segments(resample(d, minutes), minutes)):
            f = S.features(g, btc)
            reg = S.regime_series(f)
            segs.append({"id": f"{coin}{q}", "f": f, "reg": reg, "ohlc": tuple(g[x].to_numpy(float) for x in ("open", "high", "low", "close")),
                         "atr": f["atr"].to_numpy(), "idx": g.index,
                         "sig": {(n, k): S.signal(n, p, f, reg) for n, sp in S.STRATEGIES.items() for k, p in enumerate(sp["params"])}})
        out[coin] = segs
    return out


# ------------------------------------------------------------------ statistics
def boot_ci(net, week, n=2000, seed=1):
    """95% interval for the average trade, resampling whole weeks."""
    if len(net) < 10:
        return None
    g = pd.DataFrame({"n": np.asarray(net), "w": np.asarray(week)}).groupby("w")["n"].agg(["sum", "size"]).to_numpy(float)
    if len(g) < 5:
        return None
    k = np.random.default_rng(seed).integers(0, len(g), (n, len(g)))
    m = g[k, 0].sum(1) / g[k, 1].sum(1)
    return [round(float(x), 3) for x in np.percentile(m, [2.5, 97.5])]


def portfolio(tr, risk_pct=RISK_PCT, max_open=MAX_OPEN, cost_guess=1.3):
    """Trades in time order at a fixed small risk each, limited number open at once. Returns daily equity."""
    if tr is None or len(tr) == 0:
        return None
    eq, open_, daily = 1.0, [], {}
    for r in tr.sort_values("t").itertuples():
        for x in [x for x in open_ if x[0] <= r.t]:
            eq *= 1 + x[1]
            daily[x[0].floor("D")] = eq
            open_.remove(x)
        if len(open_) >= max_open:
            continue
        frac = min(0.5, risk_pct / (r.risk_pct + cost_guess))
        open_.append((r.te, frac * r.net / 100))
        open_.sort(key=lambda x: x[0])
    for x in open_:
        eq *= 1 + x[1]
        daily[x[0].floor("D")] = eq
    s = pd.Series(daily).sort_index()
    return s.reindex(pd.date_range(s.index[0], s.index[-1], freq="D")).ffill()


def dsr(rets, n_trials):
    """Deflated Sharpe Ratio: probability the true Sharpe is above what the best of n_trials lucky strategies would show.
    The spread of lucky results is the sampling error of a zero-edge strategy (1/T), not the spread between our strategies,
    which mixes in real differences such as how often each one pays fees."""
    from scipy.stats import kurtosis, norm, skew
    r = np.asarray(rets, float)
    if len(r) < 30 or r.std() == 0:
        return None
    sr = r.mean() / r.std(ddof=1)
    g = 0.5772156649
    n_trials = max(n_trials, 2)
    sr0 = math.sqrt(1 / (len(r) - 1)) * ((1 - g) * norm.ppf(1 - 1 / n_trials) + g * norm.ppf(1 - 1 / (n_trials * math.e)))
    den = math.sqrt(max(1e-12, 1 - skew(r) * sr + (kurtosis(r, fisher=False) - 1) / 4 * sr * sr))
    return round(float(norm.cdf((sr - sr0) * math.sqrt(len(r) - 1) / den)), 3)


def stats(tr):
    if tr is None or len(tr) == 0:
        return {"trades": 0}
    n = tr.net.to_numpy()
    w, l = n[n > 0], n[n <= 0]
    days = max(1.0, (tr.t.max() - tr.t.min()).total_seconds() / 86400)
    out = {"trades": int(len(n)), "per_week": round(len(n) / days * 7, 1), "win_rate": round(float((n > 0).mean()), 3), "net_pct": round(float(n.mean()), 3),
           "gross_pct": round(float(tr.gross.mean()), 3), "avg_win": round(float(w.mean()), 2) if len(w) else 0, "avg_loss": round(float(l.mean()), 2) if len(l) else 0,
           "profit_factor": round(float(w.sum() / -l.sum()), 2) if len(l) and l.sum() < 0 else None, "ci95": boot_ci(n, week_of(tr.t))}
    s = portfolio(tr)
    if s is not None and len(s) > 20:
        r = s.pct_change().fillna(s.iloc[0] - 1)
        dn = r[r < 0]
        out.update(account_return_pct=round((s.iloc[-1] - 1) * 100, 2), max_drawdown_pct=round(float((s / s.cummax().clip(lower=1) - 1).min() * 100), 2),
                   sharpe=round(float(r.mean() / r.std() * math.sqrt(365)), 2) if r.std() > 0 else None,
                   sortino=round(float(r.mean() / math.sqrt((dn ** 2).sum() / len(r)) * math.sqrt(365)), 2) if len(dn) else None)
    return out


def week_of(t):
    return (pd.DatetimeIndex(t).tz_convert(None) - pd.Timestamp("2020-01-06")).days // 7


# ------------------------------------------------------------------ regime model comparison
def hmm_fit(x, k=3, iters=20, seed=0):
    """Small Gaussian hidden Markov model fitted by EM."""
    rs = np.random.default_rng(seed)
    n, d = x.shape
    q = np.argsort(np.argsort(x[:, 1])) * k // n
    mu = np.array([x[q == j].mean(0) for j in range(k)]) + rs.normal(0, 1e-3, (k, d))
    var = np.array([x[q == j].var(0) + 1e-3 for j in range(k)])
    A = np.full((k, k), 0.05 / (k - 1)) + np.eye(k) * (0.95 - 0.05 / (k - 1))
    pi = np.full(k, 1 / k)
    for _ in range(iters):
        B = _emit(x, mu, var)
        a, sc = _forward(B, A, pi)
        b = np.ones((n, k))
        for t in range(n - 2, -1, -1):
            b[t] = A @ (B[t + 1] * b[t + 1]) / sc[t + 1]
        g = a * b
        g /= g.sum(1, keepdims=True)
        xi = A * (a[:-1].T @ (B[1:] * b[1:] / sc[1:, None]))
        A = xi / xi.sum(1, keepdims=True)
        w = g.sum(0)
        mu = g.T @ x / w[:, None]
        var = np.array([(g[:, j, None] * (x - mu[j]) ** 2).sum(0) / w[j] for j in range(k)]) + 1e-4
        pi = g[0]
    return mu, var, A, pi


def _emit(x, mu, var):
    lp = np.stack([-0.5 * (np.log(2 * np.pi * v) + (x - m) ** 2 / v).sum(1) for m, v in zip(mu, var)], 1)
    return np.exp(lp - lp.max(1, keepdims=True)) + 1e-12


def _forward(B, A, pi):
    a, sc = np.empty_like(B), np.empty(len(B))
    p = pi * B[0]
    for t in range(len(B)):
        if t:
            p = (p @ A) * B[t]
        sc[t] = p.sum()
        p = p / sc[t]
        a[t] = p
    return a, sc


def compare_regimes(seg, t_test):
    """Do regime labels tell us anything about the NEXT day? Share of next-24h variation explained, on unseen data only."""
    f, reg = seg["f"], seg["reg"]
    c = f["close"]
    fwd = (c.shift(-24) / c - 1) * 100
    x = pd.DataFrame({"r": f["ret1"], "v": np.log(f["atr_pct"])}).fillna(0)
    tr = np.asarray(f.index < t_test)
    m, s = x[tr].mean(), x[tr].std()
    z = ((x - m) / s).clip(-6, 6).to_numpy()
    par = hmm_fit(z[tr])
    hmm = _forward(_emit(z, par[0], par[1]), par[2], par[3])[0].argmax(1)       # forward-only: no peeking ahead
    ok = np.asarray(~tr & fwd.notna())

    def eta(y, g):
        d = pd.DataFrame({"y": np.asarray(y)[ok], "g": np.asarray(g)[ok]})
        return round(float(1 - (d.y - d.groupby("g").y.transform("mean")).var() / d.y.var()) * 100, 2)
    return {"rules": {"direction_explained_pct": eta(fwd, reg), "volatility_explained_pct": eta(fwd.abs(), reg)},
            "hmm_3_state": {"direction_explained_pct": eta(fwd, hmm), "volatility_explained_pct": eta(fwd.abs(), hmm)}, "test_hours": int(ok.sum())}


# ------------------------------------------------------------------ machine learning: is this setup worth taking?
def ml_models():
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    out = {"logistic": lambda: make_pipeline(StandardScaler(), LogisticRegression(C=0.05, max_iter=500)),
           "sklearn_boosting": lambda: HistGradientBoostingClassifier(max_depth=3, learning_rate=0.04, max_iter=150, min_samples_leaf=80, l2_regularization=5, random_state=0)}
    try:
        from lightgbm import LGBMClassifier
        out["lightgbm"] = lambda: LGBMClassifier(n_estimators=200, learning_rate=0.03, num_leaves=8, min_child_samples=80, reg_lambda=5, subsample=0.8, subsample_freq=1, colsample_bytree=0.8, verbose=-1, random_state=0, n_jobs=2)
    except Exception:
        pass
    try:
        from xgboost import XGBClassifier
        out["xgboost"] = lambda: XGBClassifier(n_estimators=200, learning_rate=0.03, max_depth=3, min_child_weight=40, reg_lambda=5, subsample=0.8, colsample_bytree=0.8, random_state=0, n_jobs=2)
    except Exception:
        pass
    try:
        from catboost import CatBoostClassifier
        out["catboost"] = lambda: CatBoostClassifier(iterations=250, learning_rate=0.03, depth=4, l2_leaf_reg=8, verbose=0, random_seed=0, thread_count=2, allow_writing_files=False)
    except Exception:
        pass
    return out


def purged_folds(t, te, k=5, embargo=pd.Timedelta(days=2)):
    """Time-ordered folds. Training trades that overlap the held-out period (plus an embargo) are removed."""
    edges = np.linspace(0, len(t), k + 1).astype(int)
    t, te = pd.DatetimeIndex(t), pd.DatetimeIndex(te)
    for a, b in zip(edges[:-1], edges[1:]):
        lo, hi = t[a], te[a:b].max()
        yield np.flatnonzero((te < lo - embargo) | (t > hi + embargo)), np.arange(a, b)


def ml_study(tab, t_val, t_test):
    """tab: every trade with the features known when it was signalled. Picks a model on train/validation, grades on the final test."""
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import brier_score_loss, roc_auc_score
    tab = tab.sort_values("t").reset_index(drop=True)
    emb = pd.Timedelta(days=5)
    tr, va, ts = tab[tab.te < t_val - emb], tab[(tab.t >= t_val) & (tab.te < t_test - emb)], tab[tab.t >= t_test]
    if min(len(tr), len(va), len(ts)) < 200:
        return {"note": f"not enough trades for machine learning ({len(tr)}/{len(va)}/{len(ts)})"}, None
    cols = S.ML_FEATURES + [c for c in tab.columns if c.startswith("is_")]
    X = lambda d: d[cols].astype(float).fillna(0.0)
    y = lambda d: (d.net > 0).astype(int).to_numpy()
    lg = lambda p: np.log(np.clip(p, 1e-4, 1 - 1e-4) / (1 - np.clip(p, 1e-4, 1 - 1e-4))).reshape(-1, 1)
    base = y(tr).mean()
    res, fitted = {}, {}
    for name, mk in ml_models().items():
        cv = []
        for a, b in purged_folds(tr.t, tr.te):
            if len(a) > 100 and len(set(y(tr.iloc[a]))) == 2 and len(set(y(tr.iloc[b]))) == 2:
                cv.append(roc_auc_score(y(tr.iloc[b]), mk().fit(X(tr.iloc[a]), y(tr.iloc[a])).predict_proba(X(tr.iloc[b]))[:, 1]))
        m = mk().fit(X(tr), y(tr))
        cal = LogisticRegression(C=1.0).fit(lg(m.predict_proba(X(va))[:, 1]), y(va))        # calibrate on data the model never saw
        P = lambda d, m=m, cal=cal: cal.predict_proba(lg(m.predict_proba(X(d))[:, 1]))[:, 1]
        pt = P(ts)
        best = max((q for q in (0.5, 0.7, 0.8, 0.9)), key=lambda q: va.net[P(va) >= np.quantile(P(va), q)].mean())
        cut = float(np.quantile(P(va), best))
        pick = ts[pt >= cut]
        bins = pd.DataFrame({"p": pt, "y": y(ts)}).assign(b=lambda d: pd.qcut(d.p, 5, labels=False, duplicates="drop")).groupby("b").agg(predicted=("p", "mean"), observed=("y", "mean"), n=("y", "size"))
        res[name] = {"cv_auc": round(float(np.mean(cv)), 3) if cv else None, "val_net_pct": round(float(va.net[P(va) >= cut].mean()), 3),
                     "test_auc": round(float(roc_auc_score(y(ts), pt)), 3), "test_brier": round(float(brier_score_loss(y(ts), pt)), 4),
                     "baseline_brier": round(float(brier_score_loss(y(ts), np.full(len(ts), y(va).mean()))), 4), "kept": len(pick), "of": len(ts), "cut": round(cut, 3),
                     "test_net_kept_pct": round(float(pick.net.mean()), 3) if len(pick) else None, "test_net_all_pct": round(float(ts.net.mean()), 3),
                     "ci95_kept": boot_ci(pick.net.to_numpy(), week_of(pick.t)) if len(pick) else None, "reliability": bins.round(3).to_dict("records")}
        fitted[name] = {"model": m, "cal": cal, "cols": cols, "cut": cut, "name": name}
    champ = max(res, key=lambda k: res[k]["val_net_pct"])            # chosen on validation, never on test
    r = res[champ]
    ok = bool(r["test_net_kept_pct"] and r["test_net_kept_pct"] > 0 and r["ci95_kept"] and r["ci95_kept"][0] > 0 and r["test_brier"] < r["baseline_brier"])
    return {"trades": {"train": len(tr), "validation": len(va), "test": len(ts)}, "base_win_rate": round(float(base), 3), "models": res, "champion": champ, "approved": ok}, (fitted[champ] if ok else None)


# ------------------------------------------------------------------ the full study
def study(hist, mcfg, synthetic=False, tfs=("15m", "1h", "4h"), log=print):
    t0 = time.time()
    c0 = S.costs(mcfg)
    cost_of = lambda coin: dict(c0, half_spread=0.02 if coin in MAJORS else 0.06)
    a, b = min(d.index[0] for d in hist.values()), max(d.index[-1] for d in hist.values())
    t_val, t_test = a + (b - a) * SPLIT[0], a + (b - a) * SPLIT[1]
    emb = pd.Timedelta(days=5)
    part = {"train": lambda d: d[d.te < t_val - emb], "validation": lambda d: d[(d.t >= t_val) & (d.te < t_test - emb)], "test": lambda d: d[d.t >= t_test]}
    trials, tabs, stash = [], [], {}
    regime_cmp = None
    for tf in tfs:
        fr = prepare(hist, S.TIMEFRAMES[tf])
        log(f"{tf}: features ready ({time.time() - t0:.0f}s)")
        if tf == "1h" and fr.get("BTC"):
            regime_cmp = compare_regimes(max(fr["BTC"], key=lambda s: len(s["idx"])), t_test)
        for name, sp in S.STRATEGIES.items():
            for k, p in enumerate(sp["params"]):
                for entry in ("maker", "taker"):
                    tr = trades_for(name, k, p, fr, cost_of, entry)
                    if len(tr) == 0:
                        continue
                    pre = pd.concat([part["train"](tr), part["validation"](tr)])
                    trials.append({"key": f"{name}|{tf}|{k}", "strategy": name, "tf": tf, "variant": k, "entry": entry, "tr": tr, "pre": pre})
                    if entry == "maker" and tf != "4h":
                        tabs.append(_with_features(tr, fr, name))
        stash[tf] = fr
        log(f"{tf}: {len(trials)} parameter sets tested ({time.time() - t0:.0f}s)")
    if not trials:
        return {"error": "no trades generated"}, None

    def daily(tr):
        s = portfolio(tr)
        return s.pct_change().dropna().to_numpy() if s is not None and len(s) > 40 else np.zeros(0)
    rows = []
    for name in S.STRATEGIES:
        cand = [t for t in trials if t["strategy"] == name and len(part["train"](t["tr"])) >= 60 and len(part["validation"](t["tr"])) >= 25]
        if not cand:
            rows.append({"strategy": name, "family": S.STRATEGIES[name]["family"], "passed": False, "why": ["too few trades to judge"]})
            continue
        best = max(cand, key=lambda t: min(part["train"](t["tr"]).net.mean(), part["validation"](t["tr"]).net.mean()))
        T = {k: stats(fn(best["tr"])) for k, fn in part.items()}
        test = part["test"](best["tr"])
        d = dsr(daily(test), len(trials))
        p = S.STRATEGIES[name]["params"][best["variant"]]
        stress = {}
        rng = np.random.default_rng(3)
        for lab, cm, kw in (("2x slippage", {}, {"slip_mult": 2}), ("3x slippage", {}, {"slip_mult": 3}), ("fees +25%", {"f": 1.25}, {}),
                            ("one candle late", {}, {"latency": 2}), ("30% of trades missed", {}, {"miss": 0.3, "rng": rng}), ("4x spread (thin market)", {"s": 4}, {})):
            co = lambda coin, cm=cm: dict(cost_of(coin), maker=c0["maker"] * cm.get("f", 1), taker=c0["taker"] * cm.get("f", 1), half_spread=cost_of(coin)["half_spread"] * cm.get("s", 1))
            x = part["test"](trades_for(name, best["variant"], p, stash[best["tf"]], co, best["entry"], **kw)) if len(test) else None
            stress[lab] = round(float(x.net.mean()), 3) if x is not None and len(x) else None
        why = []
        for lab in ("train", "validation", "test"):
            if (T[lab].get("net_pct") or -1) <= 0:
                why.append(f"loses money on {lab} data ({T[lab].get('net_pct')}% per trade)")
        if T["test"].get("trades", 0) < 50:
            why.append(f"only {T['test'].get('trades', 0)} trades in the final test (needs 50)")
        if not T["test"].get("ci95") or T["test"]["ci95"][0] <= 0:
            why.append("could be luck: the 95% range includes zero")
        if (d or 0) < 0.90:
            why.append(f"deflated Sharpe {d} (needs 0.90)")
        if (stress["2x slippage"] or -1) <= 0:
            why.append("profit disappears with 2x slippage")
        by = {r: {"trades": int(len(g)), "net_pct": round(float(g.net.mean()), 3)} for r, g in best["tr"][best["tr"].t >= t_val].groupby("regime") if len(g) >= 15}
        rows.append({"strategy": name, "family": S.STRATEGIES[name]["family"], "key": best["key"], "tf": best["tf"], "variant": best["variant"], "entry": best["entry"], **T,
                     "dsr": d, "stress_test_net_pct": stress, "by_regime": by, "passed": not why, "why": why})
    rows.sort(key=lambda r: -((r.get("test") or {}).get("sharpe") or -99))
    ml, model = ml_study(pd.concat(tabs, ignore_index=True), t_val, t_test) if tabs else ({"note": "no trades"}, None)
    log(f"machine learning done ({time.time() - t0:.0f}s)")
    bench = {"cash": 0.0}
    for coin in ("BTC", "ETH"):
        d = hist.get(coin)
        d = d[d.index >= t_test]["close"].resample("1D").last().dropna() if d is not None else []
        if len(d) > 20:
            r = d.pct_change().dropna()
            bench[f"hold_{coin}"] = {"return_pct": round((d.iloc[-1] / d.iloc[0] - 1) * 100, 1), "max_drawdown_pct": round(float((d / d.cummax() - 1).min() * 100), 1), "sharpe": round(float(r.mean() / r.std() * math.sqrt(365)), 2)}
    d = hist["BTC"]["close"].resample("1D").last().dropna()
    pos = (d > d.rolling(50).mean()).shift(1, fill_value=False).astype(float)
    r = (d.pct_change().fillna(0) * pos - pos.diff().abs().fillna(0) * (c0["taker"] + c0["slip"]) / 100)[d.index >= t_test]
    if len(r) > 20:
        e = (1 + r).cumprod()
        bench["simple_momentum_BTC_above_50d_average"] = {"return_pct": round((e.iloc[-1] - 1) * 100, 1), "max_drawdown_pct": round(float((e / e.cummax() - 1).min() * 100), 1), "sharpe": round(float(r.mean() / r.std() * math.sqrt(365)), 2) if r.std() > 0 else None}
    rep = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "version": S.VERSION, "synthetic": synthetic, "seconds": round(time.time() - t0),
           "data": {"source": "SYNTHETIC random data" if synthetic else "Binance public archive, 15-minute spot candles", "coins": sorted(hist), "candles_15m": int(sum(len(d) for d in hist.values())), "from": str(a)[:10], "to": str(b)[:10]},
           "split": {"validation_from": str(t_val)[:10], "test_from": str(t_test)[:10], "embargo_days": 5}, "costs_pct": {**c0, "round_trip_maker_entry": round(S.round_trip(cost_of("ADA")), 2), "round_trip_market_entry": round(S.round_trip(cost_of("ADA"), "taker"), 2)},
           "trials": len(trials), "all_trials": [{"key": t["key"], "entry": t["entry"], "trades": len(t["pre"]), "net_pct": round(float(t["pre"].net.mean()), 3) if len(t["pre"]) else None, "gross_pct": round(float(t["pre"].gross.mean()), 3) if len(t["pre"]) else None} for t in trials],
           "strategies": rows, "approved": {r["key"]: {"entry": r["entry"], "net_pct": r["test"]["net_pct"], "by_regime": r["by_regime"]} for r in rows if r["passed"]},
           "ml": ml, "regime_models": regime_cmp, "benchmarks_test_period": bench}
    return rep, model


def _with_features(tr, fr, name):
    out = []
    for (coin, seg), g in tr.groupby(["coin", "seg"]):
        f = next(s for s in fr[coin] if s["id"] == seg)["f"]
        out.append(pd.concat([g[["t", "te", "net"]].reset_index(drop=True), f.iloc[g.i.to_numpy()][S.ML_FEATURES].reset_index(drop=True)], axis=1))
    d = pd.concat(out, ignore_index=True)
    for s in S.STRATEGIES:
        d["is_" + s] = float(s == name)
    return d


def main():
    import requests
    cfg = settings.load()
    mcfg = settings.effective_mode(cfg, "crypto")
    ses = requests.Session()
    hist, missing = {}, []
    for coin in COINS:
        try:
            hist[coin] = download(coin, ses)
            print(f"{coin}: {len(hist[coin])} candles, {hist[coin].index[0]:%Y-%m} to {hist[coin].index[-1]:%Y-%m}", flush=True)
        except Exception as e:
            missing.append(coin)
            print(f"{coin}: skipped ({str(e)[:100]})", flush=True)
    if "BTC" not in hist or len(hist) < 6:
        print("Could not download enough real history, so no report was written.", file=sys.stderr)
        return 1
    rep, model = study(hist, mcfg, log=lambda *a: print(*a, flush=True))
    rep.setdefault("data", {})["missing"] = missing
    p = STATE / "lab_report.json"
    old = json.loads(p.read_text()) if p.exists() else {}
    rep["final_test_opened"] = int(old.get("final_test_opened", 0)) + 1
    STATE.mkdir(exist_ok=True)
    p.write_text(json.dumps(rep, default=str))
    mp = STATE / "ml_model.joblib"
    if model:
        import joblib
        joblib.dump(model, mp)
    elif mp.exists():
        mp.unlink()                      # the old model no longer earns its place: roll back to no model
    print("Passed:", list(rep.get("approved", {})) or "none")
    return 0


if __name__ == "__main__":
    sys.exit(main())
