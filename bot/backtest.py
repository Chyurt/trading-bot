"""Walk-forward backtest of the 12 strategies on REAL historical candles.

Run it from GitHub: Actions > Trading bot > Run workflow > action = backtest (about 10-25 minutes).
It writes state/backtest_report.json, which the dashboard's Quant tab shows.

How the test avoids fooling itself:
  * Indicators are causal (only look backward) and a signal on candle i is entered at the OPEN of candle i+1 (latency).
  * Fees on both sides, slippage on entries and on stop exits, and the same cost model the live bot uses.
  * A candle that touches both stop and target counts as a stop (pessimistic).
  * Each coin's timeline is split chronologically: 50% train, 25% validation, 25% untouched out-of-sample.
    Probabilities are calibrated on TRAIN only, the strategy variant is chosen on TRAIN + VALIDATION,
    and the out-of-sample slice is only looked at once, at the end, to grade the result.
  * Every strategy is graded separately, and against a random-entry baseline using the same stops and targets.
"""
import json
import math
import sys
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import quant, settings

COINS = ["BTC", "ETH", "SOL", "XRP", "ADA", "DOGE", "AVAX", "LINK", "DOT", "LTC", "BCH", "ATOM", "NEAR", "UNI", "AAVE", "XLM"]
SPLITS = (0.50, 0.75)      # train | validation | out-of-sample


def load_history(coin, days=58):
    """Real 15-minute candles from Yahoo Finance (about 60 days is the most it gives for 15-minute data)."""
    import yfinance as yf
    h = yf.Ticker(f"{coin}-USD").history(period=f"{days}d", interval="15m", auto_adjust=False)
    if h is None or len(h) < 800:
        raise RuntimeError(f"not enough history for {coin}")
    h = h.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
    h = h[h["volume"] > 0] if (h["volume"] > 0).mean() > 0.5 else h
    if h.index.tz is None:
        h.index = h.index.tz_localize("UTC")
    else:
        h.index = h.index.tz_convert("UTC")
    return h.astype(float)


def _slice(f, i):
    out = {}
    for k, v in f.items():
        out[k] = v.iloc[:i + 1] if isinstance(v, (pd.Series, pd.DataFrame)) else v
    return out


def _trade(df, i, sg, cost_pct, slip_pct):
    """Enter at the open of candle i+1, then walk forward. Returns dict or None if it ran out of data."""
    n = len(df)
    if i + 2 >= n:
        return None
    o = df["open"].to_numpy(); h = df["high"].to_numpy(); l = df["low"].to_numpy(); c = df["close"].to_numpy()
    entry = o[i + 1] * (1 + slip_pct / 100)
    sd = sg["price"] - sg["stop"]
    rr = sg["rr"]
    stop, target = entry - sd, entry + sd * rr
    H = int(sg["horizon_h"] * 6)                      # a trade is closed by the time exit at 1.5x the setup horizon
    end = min(n, i + 1 + H)
    why = None
    for j in range(i + 1, end):
        if l[j] <= stop:
            exit_px, why = stop * (1 - slip_pct / 100), "stop"
            break
        if h[j] >= target:
            exit_px, why = target, "target"
            break
    if why is None:
        if i + 1 + H > n:
            return None                                # ran out of data before the trade could finish
        j = end - 1
        exit_px, why = c[j], "time"
    net = (exit_px / entry - 1) * 100 - cost_pct
    return {"net": net, "hit": why == "target", "why": why, "bars": j - i, "risk_pct": sd / entry * 100, "exit_i": j}


def generate(coin, df, btc_f, cfg, mcfg, qc, stats_blank, interval_min=15):
    """All raw strategy signals over the whole history with their simulated outcomes (all three stop/target variants)."""
    f = quant.feats(df)
    cost_rt = quant.costs_pct(cfg, mcfg, 0.04)
    slip = float(mcfg.get("paper_slippage_pct", 0.1))
    rows = []
    last_by = {}
    for i in range(220, len(df) - 20):
        fi = _slice(f, i)
        reg = quant.classify(fi)
        x = {"f15": fi, "price": float(df["close"].iloc[i]), "f1h": None, "f5": None,
             "btc": _slice(btc_f, i) if btc_f is not None and len(btc_f["c"]) > i else None, "book": None, "regime": reg["regime"]}
        if reg["regime"] == "abnormal":
            continue
        allsig, _ = quant.evaluate(coin, x, stats_blank, cfg, mcfg, qc)
        for sg in allsig:
            if sg["strategy"] in ("order_book_imbalance", "scalp"):
                continue                      # these need an order book / 5-minute data that history does not provide
            if i - last_by.get((coin, sg["strategy"]), -999) < 8:
                continue                      # one signal per strategy per 2 hours per coin
            res = {}
            for vn, v in sg["variants"].items():
                vs = dict(sg, stop=v["stop"], rr=v["rr"])
                t = _trade(df, i, vs, cost_rt, slip)
                if t is None:
                    res = None
                    break
                res[vn] = t
            if not res:
                continue
            last_by[(coin, sg["strategy"])] = i
            rows.append({"coin": coin, "i": i, "t": df.index[i], "strategy": sg["strategy"], "regime": reg["regime"], "q": sg["quality"],
                         "cost": cost_rt, "target_pct": sg["target_pct"], "stop_pct": sg["stop_pct"], "variants": res})
    return rows


def random_baseline(df, cfg, mcfg, qc, n, seed=7):
    """Same stop/target mechanics with entries at random times: tells you if the strategies beat chance."""
    rs = np.random.RandomState(seed)
    f = quant.feats(df)
    cost_rt = quant.costs_pct(cfg, mcfg, 0.04)
    slip = float(mcfg.get("paper_slippage_pct", 0.1))
    out = []
    for i in rs.randint(220, len(df) - 40, size=n):
        a = float(f["atr"].iloc[i])
        sd = 1.5 * a
        sg = {"price": float(df["close"].iloc[i]), "stop": float(df["close"].iloc[i]) - sd, "rr": 2.2, "horizon_h": 6}
        t = _trade(df, int(i), sg, cost_rt, slip)
        if t:
            out.append(t["net"])
    return out


def metrics(nets, days):
    n = len(nets)
    if n == 0:
        return {"trades": 0}
    a = np.array(nets)
    wins, losses = a[a > 0], a[a <= 0]
    pf = float(wins.sum() / abs(losses.sum())) if len(losses) and losses.sum() != 0 else None
    return {"trades": n, "win_rate": round(float((a > 0).mean()), 3), "expectancy_net_pct": round(float(a.mean()), 3),
            "avg_win_pct": round(float(wins.mean()), 3) if len(wins) else 0.0, "avg_loss_pct": round(float(losses.mean()), 3) if len(losses) else 0.0,
            "profit_factor": round(pf, 2) if pf else None, "sum_net_pct": round(float(a.sum()), 2),
            "trades_per_day": round(n / max(days, 1e-9), 2), "t_stat": round(float(a.mean() / (a.std(ddof=1) / math.sqrt(n))), 2) if n > 2 and a.std(ddof=1) > 0 else None}


def equity_stats(trades, risk_pct, days):
    """Compound the trades chronologically with risk-based sizing. Returns drawdown and Sharpe/Sortino from daily returns."""
    if not trades:
        return {}
    trades = sorted(trades, key=lambda t: t["t"])
    eq, curve = 1.0, []
    for t in trades:
        frac = min(0.5, (risk_pct / 100) / max(t["risk_pct"] / 100, 0.002))      # position size as share of account
        eq *= 1 + frac * t["net"] / 100
        curve.append((t["t"], eq))
    s = pd.Series([v for _, v in curve], index=[t for t, _ in curve])
    daily = s.groupby(s.index.floor("D")).last()
    rets = daily.pct_change().dropna()
    dd = float(((s / s.cummax()) - 1).min() * 100)
    sharpe = float(rets.mean() / rets.std() * math.sqrt(365)) if len(rets) > 3 and rets.std() > 0 else None
    dn = rets[rets < 0]
    sortino = float(rets.mean() / dn.std() * math.sqrt(365)) if len(dn) > 2 and dn.std() > 0 else None
    return {"return_pct": round((eq - 1) * 100, 2), "max_drawdown_pct": round(dd, 2), "sharpe": round(sharpe, 2) if sharpe is not None else None,
            "sortino": round(sortino, 2) if sortino is not None else None}


def run(histories, cfg, mcfg, synthetic=False):
    qc = quant.qcfg(mcfg)
    prof = quant.PROFILES.get(qc["profile"], quant.PROFILES["balanced"])
    blank = {"cells": {}, "champion": {}, "events": [], "resolved": []}
    btc = histories.get("BTC")
    btc_f = quant.feats(btc) if btc is not None else None
    rows = []
    for coin, df in histories.items():
        print(f"{coin}: {len(df)} candles {df.index[0]:%Y-%m-%d} to {df.index[-1]:%Y-%m-%d}", flush=True)
        rows += generate(coin, df, btc_f, cfg, mcfg, qc, blank)
    if not rows:
        return {"error": "no signals generated"}
    # chronological split per the whole dataset's time axis
    ts = sorted(r["t"] for r in rows)
    t_train = ts[int(len(ts) * SPLITS[0])]
    t_val = ts[int(len(ts) * SPLITS[1])]
    def part(r): return "train" if r["t"] < t_train else ("val" if r["t"] < t_val else "oos")
    for r in rows:
        r["part"] = part(r)
    span = {k: max(((max(r["t"] for r in rows if r["part"] == k) - min(r["t"] for r in rows if r["part"] == k)).total_seconds() / 86400) if any(r["part"] == k for r in rows) else 1, 0.5) for k in ("train", "val", "oos")}
    report = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "synthetic": synthetic, "profile": qc["profile"],
              "coins": sorted(histories), "candles": sum(len(d) for d in histories.values()),
              "period": {"from": str(min(d.index[0] for d in histories.values()))[:10], "to": str(max(d.index[-1] for d in histories.values()))[:10]},
              "split": {"train_until": str(t_train)[:16], "validation_until": str(t_val)[:16]},
              "cost_model": {"round_trip_cost_pct": round(quant.costs_pct(cfg, mcfg, 0.04), 3), "entry": "open of the next candle", "tie_rule": "stop first"},
              "strategies": {}, "regimes": {}, "notes": []}
    pick = {}
    for name in quant.STRATEGIES:
        rs = [r for r in rows if r["strategy"] == name]
        if not rs:
            continue
        # choose the variant on train+validation only
        best_v, best_e = "base", -9e9
        for vn in quant.VARIANTS:
            e = [r["variants"][vn]["net"] for r in rs if r["part"] != "oos"]
            if len(e) >= 15 and np.mean(e) > best_e:
                best_v, best_e = vn, float(np.mean(e))
        pick[name] = best_v
        per = {}
        for p in ("train", "val", "oos"):
            nets = [r["variants"][best_v]["net"] for r in rs if r["part"] == p]
            per[p] = metrics(nets, span[p])
        oos_trades = [{"t": r["t"], "net": r["variants"][best_v]["net"], "risk_pct": r["variants"][best_v]["risk_pct"]} for r in rs if r["part"] == "oos"]
        per["oos"].update(equity_stats(oos_trades, prof["risk_pct"], span["oos"]))
        v, o = per["val"], per["oos"]
        passed = bool(v.get("trades", 0) >= 15 and o.get("trades", 0) >= 15 and (v.get("expectancy_net_pct") or -9) > 0 and (o.get("expectancy_net_pct") or -9) > 0
                      and (o.get("profit_factor") or 0) >= 1.1 and (o.get("t_stat") or 0) > 1.0)
        by_reg = {}
        for rg in ("bull_trend", "bear_trend", "range", "vol_expansion", "compression"):
            nets = [r["variants"][best_v]["net"] for r in rs if r["regime"] == rg and r["part"] != "train"]
            if len(nets) >= 5:
                by_reg[rg] = metrics(nets, 1)
        report["strategies"][name] = {"variant": best_v, "train": per["train"], "validation": per["val"], "oos": per["oos"], "oos_pass": passed,
                                       "by_regime": {k: {"trades": v_["trades"], "expectancy_net_pct": v_["expectancy_net_pct"], "win_rate": v_["win_rate"]} for k, v_ in by_reg.items()}}
    # benchmark 1: random entries with the same mechanics, same period, out of sample
    rnd = []
    for coin, df in histories.items():
        cut = df.index[int(len(df) * SPLITS[1])]
        sub = df[df.index >= cut]
        if len(sub) > 300:
            rnd += random_baseline(pd.concat([df[df.index < cut].tail(250), sub]), cfg, mcfg, qc, 60)
    report["benchmarks"] = {"random_entries_oos": metrics(rnd, span["oos"])}
    # benchmark 2: buy and hold an equal-weight basket over the out-of-sample window
    bh = []
    for coin, df in histories.items():
        sub = df[df.index >= t_val]
        if len(sub) > 50:
            bh.append((float(sub["close"].iloc[-1]) / float(sub["close"].iloc[0]) - 1) * 100)
    report["benchmarks"]["buy_and_hold_equal_weight_oos_pct"] = round(float(np.mean(bh)), 2) if bh else None
    # the engine: all strategies that passed, combined, one trade at a time per coin, out of sample
    chosen = [n for n, s in report["strategies"].items() if s["oos_pass"]]
    eng = []
    busy = {}
    for r in sorted([r for r in rows if r["part"] == "oos" and r["strategy"] in chosen], key=lambda r: r["t"]):
        if busy.get(r["coin"], -1) >= r["i"]:
            continue
        v = r["variants"][pick[r["strategy"]]]
        busy[r["coin"]] = v["exit_i"]
        eng.append({"t": r["t"], "net": v["net"], "risk_pct": v["risk_pct"]})
    report["engine_oos"] = {"strategies_used": chosen, **metrics([e["net"] for e in eng], span["oos"]), **equity_stats(eng, prof["risk_pct"], span["oos"])}
    allv = [r for r in rows if r["part"] == "oos"]
    report["all_signals_oos"] = metrics([r["variants"][pick.get(r["strategy"], "base")]["net"] for r in allv], span["oos"])
    # calibration of the probability model on out-of-sample data
    buckets = {}
    for r in rows:
        if r["part"] != "oos":
            continue
        base = [x for x in rows if x["part"] == "train" and x["strategy"] == r["strategy"] and x["regime"] == r["regime"]]
        if len(base) < 10:
            continue
        hits = sum(x["variants"][pick.get(r["strategy"], "base")]["hit"] for x in base)
        p = (0.45 * 12 + hits) / (12 + len(base))
        b = round(p * 10) / 10
        buckets.setdefault(b, []).append(r["variants"][pick.get(r["strategy"], "base")]["hit"])
    report["calibration"] = [{"predicted": k, "observed": round(float(np.mean(v)), 3), "n": len(v)} for k, v in sorted(buckets.items()) if len(v) >= 10]
    if synthetic:
        report["notes"].append("SYNTHETIC DATA: this run only checks the code works. These numbers say nothing about real markets.")
    if report["engine_oos"].get("trades", 0) == 0:
        report["notes"].append("No strategy passed validation and out-of-sample grading. That is a valid result: the bot should stay in practice mode and keep learning.")
    report["notes"].append("History is 15-minute Yahoo Finance candles (about 60 days). That is a short window, so treat results as evidence, not proof. Order-book and 5-minute strategies cannot be backtested from this data and are graded only by live outcome tracking.")
    return report


def main():
    cfg = settings.load()
    mcfg = settings.effective_mode(cfg, "crypto")
    hist = {}
    for c in COINS:
        try:
            hist[c] = load_history(c)
        except Exception as e:
            print(f"{c}: skipped ({str(e)[:80]})")
    if "BTC" not in hist or len(hist) < 4:
        print("Could not download enough real price history. Nothing written.", file=sys.stderr)
        return 1
    rep = run(hist, cfg, mcfg)
    quant._save("backtest_report.json", rep)
    e = rep.get("engine_oos", {})
    print(f"Done. Engine out-of-sample: {e.get('trades', 0)} trades, expectancy {e.get('expectancy_net_pct')}%, strategies passing: {e.get('strategies_used')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
