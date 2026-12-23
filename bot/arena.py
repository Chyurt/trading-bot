"""Virtual portfolios racing on the same live setups, $100 pretend money each. No orders, no effect on the account.

Every new setup goes to every portfolio, which enters and exits by its own rules. Results come from the same exit engine as the history study,
run on the real candles that followed. State: state/arena.json."""
import json
import math

import numpy as np
import pandas as pd

from . import exits as X, strategies as S
from .settings import ROOT

PATH = ROOT / "state" / "arena.json"
START, RISK, MAX_OPEN = 100.0, 0.25, 8
OWN = "own"                              # use the strategy's own stop, target and trailing
SAVER = {"sl_atr": 2, "tp_r": 2.5, "maker_tp": 1}
B = {
    "Control: 6% target, 2% stop": {"how": "market", "exit": {"sl": 2, "tp": 6}},
    "Current bot rules": {"how": "maker", "exit": OWN},
    "Momentum only": {"how": "maker", "exit": SAVER, "only": ["momentum_breakout"]},
    "Pullbacks only": {"how": "maker", "exit": SAVER, "only": ["momentum_pullback"]},
    "Breakouts only": {"how": "maker", "exit": SAVER, "only": ["volatility_breakout"]},
    "Mean reversion only": {"how": "maker", "exit": SAVER, "only": ["mean_reversion"]},
    "Strongest coins only": {"how": "maker", "exit": SAVER, "only": ["relative_strength"]},
    "Needs order-book support": {"how": "maker", "exit": SAVER, "flow": True},
    "Machine learning filter": {"how": "maker", "exit": SAVER, "ml": True},
    "Wider stops by volatility": {"how": "maker", "exit": {"sl_atr": 3, "tp_r": 2.5, "maker_tp": 1}},
    "Profit lock ladder": {"how": "maker", "exit": {"sl_atr": 2.5, "tp_r": 3, "maker_tp": 1, "ladder": X.LADDER}},
    "Sell in parts": {"how": "maker", "exit": {"sl_atr": 2.5, "partial": X.PARTIAL, "trail": 3, "trail_after": 1.5}},
    "Fee saver: buy dips, waiting target": {"how": "pullback", "exit": SAVER},
    "Combined: slower charts, dips, quick exit when wrong": {"how": "pullback", "exit": {"sl_atr": 3, "tp_r": 2.5, "maker_tp": 1, "stall": 12}, "tf": ["1h", "4h"], "btc_up": True},
}


def load():
    try:
        return json.loads(PATH.read_text())
    except Exception:
        return {"pending": [], "books": {}, "recent": []}


def save(a):
    PATH.parent.mkdir(exist_ok=True)
    t = PATH.with_suffix(".tmp")
    t.write_text(json.dumps(a, separators=(",", ":")))
    t.replace(PATH)


def ml_ok(x):
    """The best model from the history study. It did not pass there, so it only gets to run here, as an experiment."""
    try:
        m = json.loads((ROOT / "state" / "arena_model.json").read_text())
    except Exception:
        return None
    z = sum(w * ((x.get(k) or 0) - u) / (s or 1) for k, w, u, s in zip(m["cols"], m["coef"], m["mean"], m["scale"])) + m["b"]
    return 1 / (1 + math.exp(-max(-30, min(30, z)))) >= m["cut"]


def offer(a, g, mic):
    """Give one new setup to every portfolio whose rules accept it."""
    x = g.get("x") or {}
    who = []
    for name, b in B.items():
        if b.get("only") and g["strategy"] not in b["only"]:
            continue
        if b.get("tf") and g["tf"] not in b["tf"]:
            continue
        if b.get("btc_up") and (x.get("btc_trend") or 0) <= 0:
            continue
        if b.get("flow") and not (mic and mic.get("imbalance_10", 0) > 0 and mic.get("trade_delta_60s", 0) > 0):
            continue
        if b.get("ml") and not ml_ok(x):
            continue
        who.append(name)
    if any(p["sym"] == g["sym"] and p["tf"] == g["tf"] and p["strategy"] == g["strategy"] and g["bar"] - p["bar"] < 8 * S.TIMEFRAMES[g["tf"]] * 60 for p in a["pending"]):
        return                                                   # the same move, still going: one trade per move
    a["pending"].append({k: g[k] for k in ("sym", "tf", "strategy", "bar", "atr", "params", "regime", "cost")} | {"who": who})
    a["pending"] = a["pending"][-3000:]


def own_exit(p):
    return {"sl_atr": p["stop"], "tp_r": p["rr"], "trail": p["trail"], "bars": p["bars"] + 1}


def outcome(p, name, df):
    """('wait' | 'unfilled' | 'done' | 'lost', result) for one setup in one portfolio."""
    i = int(df.index.searchsorted(pd.Timestamp(p["bar"], unit="s", tz="UTC")))
    if i >= len(df) or int(df.index[i].timestamp()) != p["bar"]:
        return ("lost" if i == 0 else "wait"), None
    b = B[name]
    cf = own_exit(p["params"]) if b["exit"] == OWN else b["exit"]
    H = cf.get("bars", 96)
    n = len(df)
    o = []
    for k in ("open", "high", "low", "close"):
        v = df[k].to_numpy(float)[i:]
        o.append(np.concatenate([v, np.full(H + 10, v[-1] if k == "close" else df["close"].iloc[-1])]))
    real = n - i                                                  # candles that truly exist; the rest is padding that must not decide anything
    e = X.enter(tuple(o), [0], np.full(len(o[0]), p["atr"]), b["how"], p["cost"], H)
    if e is None:
        return ("unfilled" if real > 8 else "wait"), None
    if e["e"][0] >= real:
        return "wait", None
    r = X.run(e, cf, p["cost"])
    if e["e"][0] + r["bars"][0] > real:
        return "wait", None
    return "done", {k: float(v[0]) for k, v in r.items()} | {"end": int(p["bar"] + (e["e"][0] + r["bars"][0]) * S.TIMEFRAMES[p["tf"]] * 60)}


def book(a, name):
    return a["books"].setdefault(name, {"eq": START, "peak": START, "dd": 0.0, "n": 0, "w": 0, "net": 0.0, "gross": 0.0, "fees": 0.0, "win_sum": 0.0, "loss_sum": 0.0, "streak": 0, "worst_streak": 0, "missed": 0, "days": {}, "reg": {}, "blocks": {}, "curve": []})


def settle(a, bars, now_ts):
    """Finish whatever can be finished, in the order trades really ended."""
    done, keep, mark = [], [], a.setdefault("mark", {})
    ready = {tf for tf, m in S.TIMEFRAMES.items() if mark.get(tf) != int(now_ts // (m * 60))}     # only look again when a new candle has finished
    for tf in ready:
        mark[tf] = int(now_ts // (S.TIMEFRAMES[tf] * 60))
    for p in a["pending"]:
        if p["tf"] not in ready:
            keep.append(p)
            continue
        left = []
        try:
            df = bars(p["sym"], p["tf"])
        except Exception:
            df = None
        for name in p["who"]:
            if name not in B:
                continue
            st, r = outcome(p, name, df) if df is not None else ("wait", None)
            if st == "wait" and now_ts - p["bar"] < 110 * S.TIMEFRAMES[p["tf"]] * 60:
                left.append(name)
            elif st == "done":
                done.append((r["end"], name, p, r))
            elif st == "unfilled":
                book(a, name)["missed"] += 1
        if left:
            keep.append({**p, "who": left})
    a["pending"] = keep
    for end, name, p, r in sorted(done, key=lambda x: x[0]):
        b = book(a, name)
        x = r["net"]
        size = min(0.5, RISK / (r["risk"] + 1.3))                 # same small planned loss for everyone
        b["eq"] *= 1 + size * x / 100
        b["peak"] = max(b["peak"], b["eq"])
        b["dd"] = max(b["dd"], (1 - b["eq"] / b["peak"]) * 100)
        b["n"] += 1; b["w"] += x > 0; b["net"] += x; b["gross"] += r["gross"]; b["fees"] += r["fees"]
        b["win_sum" if x > 0 else "loss_sum"] += x
        b["streak"] = 0 if x > 0 else b["streak"] + 1
        b["worst_streak"] = max(b["worst_streak"], b["streak"])
        d = str(pd.Timestamp(end, unit="s").date())
        b["days"][d] = round(b["days"].get(d, 0) + size * x, 4)
        g = b["reg"].setdefault(p["regime"], [0, 0.0]); g[0] += 1; g[1] = round(g[1] + x, 3)
        q = b["blocks"].setdefault(str(int(p["bar"] // 10800)), [0.0, 0]); q[0] = round(q[0] + x, 3); q[1] += 1
        b["curve"] = (b["curve"] + [[end, round(b["eq"], 3)]])[-400:]
        a["recent"] = (a["recent"] + [{"t": end, "who": name, "sym": p["sym"], "s": p["strategy"], "tf": p["tf"], "net": round(x, 2)}])[-60:]
    return len(done)


def table(a):
    """League table, best first, with an honest error bar (setups from the same 3 hours count as one piece of evidence)."""
    out = []
    for name in B:
        b = book(a, name)
        n = b["n"]
        row = {"name": name, "equity": round(b["eq"], 2), "trades": n, "waiting": sum(name in p["who"] for p in a["pending"]), "missed": b["missed"]}
        if n:
            q = np.array(list(b["blocks"].values()), float)
            k, m = len(q), b["net"] / n
            se = math.sqrt(((q[:, 0] - m * q[:, 1]) ** 2).sum() * k / (k - 1)) / n if k > 1 else None
            days = list(b["days"].values())
            sd = float(np.std(days)) if len(days) > 4 else 0
            l = n - b["w"]
            row.update(net=round(m, 3), gross=round(b["gross"] / n, 3), fees=round(b["fees"] / n, 2), win=round(b["w"] / n * 100), avg_win=round(b["win_sum"] / b["w"], 2) if b["w"] else None, avg_loss=round(b["loss_sum"] / l, 2) if l else None,
                       pf=round(b["win_sum"] / -b["loss_sum"], 2) if b["loss_sum"] else None, max_dd=round(b["dd"], 2), streak=b["worst_streak"], good_days=round(sum(d > 0 for d in days) / len(days) * 100), low=round(m - 1.65 * se, 2) if se else None, high=round(m + 1.65 * se, 2) if se else None,
                       sharpe=round(float(np.mean(days)) / sd * 365 ** .5, 2) if sd else None, blocks=k, proven=bool(se and n >= 100 and k >= 40 and m - 1.65 * se > 0))
        out.append(row)
    return sorted(out, key=lambda r: (-(r.get("net") if r.get("net") is not None else -99)))
