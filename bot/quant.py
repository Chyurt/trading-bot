"""Quantitative day-trading engine: regimes, 12 independent strategies, an explainable opportunity score,
calibrated probabilities, outcome tracking of EVERY candidate (taken or not), and inactivity diagnostics.

Spot, long-only, no leverage. Plain code: no AI calls, so it can look at every coin on every check.
Probabilities start from a small prior and are replaced by observed outcomes as they accumulate; until a
strategy has enough resolved outcomes it is labelled 'probation' and is never allowed to touch real money.
"""
import json
import math
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from .settings import ROOT

STATE = ROOT / "state"

# ------------------------------------------------------------------ profiles
PROFILES = {   # how picky the engine is. Aggressive = more validated opportunities and faster entries, not more risk per trade.
    "conservative": {"min_ev_pct": 0.35, "min_p": 0.50, "min_cost_ratio": 3.0, "risk_pct": 0.75, "min_quality": 0.55},
    "balanced":     {"min_ev_pct": 0.15, "min_p": 0.44, "min_cost_ratio": 2.2, "risk_pct": 1.25, "min_quality": 0.45},
    "aggressive":   {"min_ev_pct": 0.05, "min_p": 0.40, "min_cost_ratio": 1.7, "risk_pct": 2.0,  "min_quality": 0.38},
}
DEFAULTS = {"profile": "aggressive", "min_validated_n": 30, "idle_hours": 4, "max_drawdown_pct": 25,
            "stale_halt_frac": 0.5, "max_pending": 500, "record_gap_min": 45, "corr_limit": 0.85, "finalists": 6}

# variants of each strategy's stop/target distances: tracked side by side on the same signals (champion/challenger)
VARIANTS = {"base": (1.0, 1.0), "tight": (0.75, 1.3), "wide": (1.3, 0.9)}   # (stop multiplier, reward:risk multiplier)

STRATEGIES = {  # name: (family, base stop in ATRs, base reward:risk, horizon hours)
    "momentum": ("trend", 1.5, 2.2, 6), "breakout": ("structure", 1.4, 2.4, 6), "breakout_retest": ("structure", 1.2, 2.6, 6),
    "trend_continuation": ("trend", 1.4, 2.4, 8), "mean_reversion": ("reversion", 1.6, 1.8, 4), "range_trading": ("reversion", 1.3, 1.7, 5),
    "volatility_expansion": ("structure", 1.5, 2.6, 6), "liquidity_sweep": ("reversion", 1.1, 2.6, 5),
    "order_book_imbalance": ("flow", 1.2, 2.0, 2), "volume_anomaly": ("flow", 1.4, 2.2, 4),
    "relative_strength": ("relative", 1.5, 2.3, 8), "scalp": ("micro", 1.2, 1.7, 1.5),
}
# how well each strategy suits each regime (prior knowledge, 0 = never run it there). Learned results override this.
AFFINITY = {
    "momentum":             {"bull_trend": 1.0, "vol_expansion": 0.9, "range": 0.3, "compression": 0.3, "bear_trend": 0.3, "abnormal": 0.0},
    "breakout":             {"bull_trend": 0.9, "vol_expansion": 1.0, "compression": 1.0, "range": 0.6, "bear_trend": 0.3, "abnormal": 0.0},
    "breakout_retest":      {"bull_trend": 1.0, "vol_expansion": 0.8, "compression": 0.7, "range": 0.6, "bear_trend": 0.3, "abnormal": 0.0},
    "trend_continuation":   {"bull_trend": 1.0, "vol_expansion": 0.6, "range": 0.2, "compression": 0.2, "bear_trend": 0.0, "abnormal": 0.0},
    "mean_reversion":       {"range": 1.0, "bear_trend": 0.6, "compression": 0.6, "bull_trend": 0.6, "vol_expansion": 0.5, "abnormal": 0.0},
    "range_trading":        {"range": 1.0, "compression": 0.8, "bull_trend": 0.3, "bear_trend": 0.2, "vol_expansion": 0.2, "abnormal": 0.0},
    "volatility_expansion": {"compression": 1.0, "vol_expansion": 0.8, "range": 0.6, "bull_trend": 0.6, "bear_trend": 0.3, "abnormal": 0.0},
    "liquidity_sweep":      {"range": 1.0, "bear_trend": 0.8, "bull_trend": 0.8, "vol_expansion": 0.7, "compression": 0.7, "abnormal": 0.2},
    "order_book_imbalance": {"range": 0.8, "bull_trend": 0.8, "bear_trend": 0.6, "vol_expansion": 0.7, "compression": 0.8, "abnormal": 0.0},
    "volume_anomaly":       {"vol_expansion": 1.0, "bull_trend": 0.8, "range": 0.7, "compression": 0.8, "bear_trend": 0.5, "abnormal": 0.2},
    "relative_strength":    {"bear_trend": 0.9, "bull_trend": 0.9, "range": 0.7, "vol_expansion": 0.6, "compression": 0.6, "abnormal": 0.0},
    "scalp":                {"bull_trend": 0.9, "range": 0.8, "vol_expansion": 0.5, "compression": 0.5, "bear_trend": 0.3, "abnormal": 0.0},
}


def qcfg(mcfg):
    c = dict(DEFAULTS)
    c.update(mcfg.get("quant") or {})
    return c


# ------------------------------------------------------------------ indicators
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(c, n=14):
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(50)


def atr(df, n=14):
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def adx(df, n=14):
    up, dn = df["high"].diff(), -df["low"].diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    a = atr(df, n).replace(0, np.nan)
    pdi = 100 * pd.Series(pdm, index=df.index).ewm(alpha=1 / n, adjust=False).mean() / a
    mdi = 100 * pd.Series(mdm, index=df.index).ewm(alpha=1 / n, adjust=False).mean() / a
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False).mean().fillna(0), pdi.fillna(0), mdi.fillna(0)


def feats(df):
    """Everything the strategies need from one timeframe, computed once."""
    c, h, l, v = df["close"], df["high"], df["low"], df["volume"]
    a = atr(df)
    ma20, sd20 = c.rolling(20).mean(), c.rolling(20).std()
    bbw = ((4 * sd20) / ma20).dropna()
    vm, vs = v.rolling(30).mean(), v.rolling(30).std()
    ad, pdi, mdi = adx(df)
    return {"df": df, "c": c, "h": h, "l": l, "o": df["open"], "v": v, "atr": a, "rsi": rsi(c), "ema9": ema(c, 9), "ema21": ema(c, 21),
            "ema50": ema(c, 50), "bb_up": ma20 + 2 * sd20, "bb_lo": ma20 - 2 * sd20, "bbw": bbw, "adx": ad, "pdi": pdi, "mdi": mdi,
            "vz": ((v - vm) / vs.replace(0, np.nan)).fillna(0), "vr": (v / vm.replace(0, np.nan)).fillna(1)}


def _last(s, i=-1):
    return float(s.iloc[i])


# ------------------------------------------------------------------ regime
def classify(f15, f1h=None):
    """strong bull / strong bear / sideways / volatility expansion / compression / abnormal, with the numbers behind it."""
    c, a = f15["c"], f15["atr"]
    if len(c) < 120:
        return {"regime": "abnormal", "why": "not enough price history"}
    ret = c.iloc[-200:].pct_change().dropna()
    z = abs(float(ret.iloc[-1])) / (float(ret.tail(100).std()) or 1e-9)
    atr_ratio = float(a.iloc[-5:].mean()) / (float(a.tail(80).mean()) or 1e-9)
    bw = f15["bbw"].tail(120)
    bw_pct = float((bw <= bw.iloc[-1]).mean())
    ref = f1h if f1h is not None and len(f1h["c"]) > 60 else f15
    adx_v, pdi, mdi = _last(ref["adx"]), _last(ref["pdi"]), _last(ref["mdi"])
    up = _last(ref["ema9"]) > _last(ref["ema21"]) > _last(ref["ema50"])
    dn = _last(ref["ema9"]) < _last(ref["ema21"]) < _last(ref["ema50"])
    info = {"adx": round(adx_v, 1), "atr_ratio": round(atr_ratio, 2), "bb_width_pctile": round(bw_pct, 2), "last_bar_z": round(z, 1)}
    if z > 7:
        return {"regime": "abnormal", "why": f"last candle moved {z:.0f} standard deviations: unstable", **info}
    if atr_ratio > 1.6:
        return {"regime": "vol_expansion", "why": f"volatility is {atr_ratio:.1f}x its normal level", **info}
    if adx_v > 23 and up and pdi > mdi:
        return {"regime": "bull_trend", "why": f"strong uptrend (ADX {adx_v:.0f}, averages stacked up)", **info}
    if adx_v > 23 and dn and mdi > pdi:
        return {"regime": "bear_trend", "why": f"strong downtrend (ADX {adx_v:.0f}, averages stacked down)", **info}
    if bw_pct < 0.2 and atr_ratio < 0.85:
        return {"regime": "compression", "why": "volatility is squeezed tight, a breakout is likely", **info}
    return {"regime": "range", "why": f"no strong trend (ADX {adx_v:.0f}): sideways", **info}


# ------------------------------------------------------------------ strategies
def _sig(name, quality, reasons, stop_ref=None, invalid=None):
    return {"strategy": name, "family": STRATEGIES[name][0], "quality": round(max(0.0, min(1.0, quality)), 3),
            "reasons": reasons, "stop_ref": stop_ref, "invalid_below": invalid}


def s_momentum(x):
    f, px = x["f15"], x["price"]
    r1 = (px / float(f["c"].iloc[-5]) - 1) * 100 if len(f["c"]) > 5 else 0
    ok = r1 >= 0.5 and _last(f["ema9"]) > _last(f["ema21"]) and px > _last(f["ema21"]) and 52 <= _last(f["rsi"]) <= 78 and _last(f["vz"]) > 0
    if not ok:
        return None
    q = 0.45 + min(r1, 2.5) / 8 + min(_last(f["vz"]), 3) / 12
    return _sig("momentum", q, [f"+{r1:.2f}% in the last hour", f"RSI {_last(f['rsi']):.0f}", f"volume z {_last(f['vz']):.1f}"], invalid=_last(f["ema21"]))


def s_breakout(x):
    f, px = x["f15"], x["price"]
    hi = float(f["h"].iloc[-21:-1].max())
    rng = _last(f["h"]) - _last(f["l"])
    pos = (px - _last(f["l"])) / rng if rng > 0 else 0.5
    if px > hi and _last(f["vr"]) >= 1.4 and pos >= 0.65 and px < hi + 1.5 * _last(f["atr"]):
        q = 0.5 + min(_last(f["vr"]) - 1.4, 2) / 5 + (pos - 0.65)
        return _sig("breakout", q, [f"broke the 20-candle high {hi:.6g}", f"volume {_last(f['vr']):.1f}x normal", "not yet extended (<1.5 ATR above)"], invalid=hi - 0.3 * _last(f["atr"]))
    return None


def s_retest(x):
    f, px = x["f15"], x["price"]
    c, h = f["c"], f["h"]
    if len(c) < 50:
        return None
    level = float(h.iloc[-40:-12].max())
    broke = (c.iloc[-12:-1] > level).any()
    a = _last(f["atr"])
    near = abs(px - level) <= 0.5 * a and px >= level - 0.15 * a
    bullish = _last(f["c"]) > _last(f["o"])
    if broke and near and bullish and px > _last(f["ema50"]):
        return _sig("breakout_retest", 0.55 + 0.15 * (_last(f["vr"]) > 1), [f"broke {level:.6g} earlier, retesting it as support", "bullish candle holding the level"], invalid=level - 0.4 * a)
    return None


def s_trend(x):
    f, f1, px = x["f15"], x["f1h"], x["price"]
    if f1 is None:
        return None
    up = _last(f1["ema9"]) > _last(f1["ema21"]) > _last(f1["ema50"]) and _last(f1["adx"]) > 18
    a = _last(f["atr"])
    pull = float(f["l"].iloc[-3:].min()) <= _last(f["ema21"]) + 0.2 * a and px > _last(f["ema21"])
    if up and pull and _last(f["c"]) > _last(f["o"]) and 40 <= _last(f["rsi"]) <= 65:
        return _sig("trend_continuation", 0.6 + min(_last(f1["adx"]) - 18, 20) / 80, ["1h uptrend intact", "15m pullback to the 21-average held", "bullish candle after the dip"], invalid=_last(f["ema21"]) - 0.5 * a)
    return None


def s_meanrev(x):
    f, px = x["f15"], x["price"]
    stretched = px < _last(f["bb_lo"]) * 1.002 or _last(f["rsi"]) < 30 or float(f["rsi"].iloc[-4:-1].min()) < 28
    turn = _last(f["c"]) > _last(f["o"]) and _last(f["c"]) > float(f["c"].iloc[-2])
    if stretched and turn and x["regime"] != "abnormal":
        low = float(f["l"].iloc[-6:].min())
        return _sig("mean_reversion", 0.45 + (30 - min(_last(f["rsi"]), 30)) / 60 + 0.1, [f"stretched below its range (RSI {_last(f['rsi']):.0f})", "first up-candle after the drop"], invalid=low - 0.1 * _last(f["atr"]))
    return None


def s_range(x):
    f, px = x["f15"], x["price"]
    if x["regime"] not in ("range", "compression"):
        return None
    hi, lo = float(f["h"].iloc[-48:].max()), float(f["l"].iloc[-48:].min())
    if hi <= lo:
        return None
    pos = (px - lo) / (hi - lo)
    width = (hi / lo - 1) * 100
    if pos <= 0.22 and width >= 1.6 and _last(f["rsi"]) < 48 and _last(f["c"]) >= _last(f["o"]):
        return _sig("range_trading", 0.5 + (0.22 - pos), [f"bottom {pos * 100:.0f}% of a {width:.1f}% wide range", "target is the middle of the range"], stop_ref=lo - 0.3 * _last(f["atr"]), invalid=lo - 0.3 * _last(f["atr"]))
    return None


def s_volexp(x):
    f, px = x["f15"], x["price"]
    bw = f["bbw"]
    if len(bw) < 60:
        return None
    squeezed = float((bw.iloc[-12:-1].min() <= bw.tail(100).quantile(0.2)))
    big = (_last(f["h"]) - _last(f["l"])) >= 1.6 * float(f["atr"].iloc[-2])
    if squeezed and big and px > _last(f["bb_up"]) * 0.998 and _last(f["c"]) > _last(f["o"]):
        return _sig("volatility_expansion", 0.55 + min(_last(f["vr"]), 3) / 15, ["volatility squeeze just released upward", f"range {((_last(f['h']) - _last(f['l'])) / float(f['atr'].iloc[-2])):.1f}x normal"], invalid=_last(f["ema21"]))
    return None


def s_sweep(x):
    f, px = x["f15"], x["price"]
    if len(f["c"]) < 40:
        return None
    swing = float(f["l"].iloc[-25:-2].min())
    lo, hi, cl = _last(f["l"]), _last(f["h"]), _last(f["c"])
    rng = hi - lo
    wick = (min(cl, _last(f["o"])) - lo) / rng if rng > 0 else 0
    if lo < swing - 0.1 * _last(f["atr"]) and cl > swing and wick >= 0.5 and _last(f["vr"]) >= 1.1:
        return _sig("liquidity_sweep", 0.58 + min(wick - 0.5, 0.3), [f"wicked below the swing low {swing:.6g} then closed back above", f"long lower wick ({wick * 100:.0f}% of the candle)"], stop_ref=lo - 0.15 * _last(f["atr"]), invalid=lo)
    return None


def s_book(x):
    b = x.get("book")
    f, px = x["f15"], x["price"]
    if not b or b.get("spread_pct", 9) > 0.15:
        return None
    if b["imbalance"] >= 1.8 and float(f["c"].iloc[-1]) >= float(f["c"].iloc[-4]) * 0.998:
        return _sig("order_book_imbalance", 0.45 + min(b["imbalance"] - 1.8, 2) / 6, [f"{b['imbalance']:.1f}x more buy than sell orders near the price", f"spread only {b['spread_pct']:.3f}%"], invalid=_last(f["ema21"]))
    return None


def s_volanom(x):
    f, px = x["f15"], x["price"]
    body = _last(f["c"]) - _last(f["o"])
    a = _last(f["atr"])
    if _last(f["vz"]) >= 3 and body >= 0.8 * a and px - _last(f["ema21"]) <= 2.2 * a:
        return _sig("volume_anomaly", 0.5 + min(_last(f["vz"]) - 3, 3) / 10, [f"volume {_last(f['vz']):.1f} standard deviations above normal", "strong up-candle, not yet far from its average"], invalid=_last(f["o"]))
    return None


def s_relstr(x):
    f, px, bt = x["f15"], x["price"], x.get("btc")
    if bt is None:
        return None
    n = 16
    if len(f["c"]) <= n or len(bt["c"]) <= n:
        return None
    mine = (px / float(f["c"].iloc[-n]) - 1) * 100
    theirs = (float(bt["c"].iloc[-1]) / float(bt["c"].iloc[-n]) - 1) * 100
    lead = mine - theirs
    if lead >= 1.5 and mine > 0.5 and px > _last(f["ema21"]) and _last(f["rsi"]) < 75:
        return _sig("relative_strength", 0.5 + min(lead, 6) / 20, [f"up {mine:.1f}% in 4h vs Bitcoin {theirs:+.1f}%", "leading the market and above its 21-average"], invalid=_last(f["ema21"]))
    return None


def s_scalp(x):
    f5, px = x.get("f5"), x["price"]
    if f5 is None or len(f5["c"]) < 60:
        return None
    a = _last(f5["atr"])
    micro_up = _last(f5["ema9"]) > _last(f5["ema21"]) > _last(f5["ema50"])
    touch = float(f5["l"].iloc[-3:].min()) <= _last(f5["ema9"]) + 0.1 * a
    if micro_up and touch and px > _last(f5["ema9"]) and _last(f5["c"]) > _last(f5["o"]) and 42 <= _last(f5["rsi"]) <= 62:
        return _sig("scalp", 0.5, ["5-minute uptrend, pullback to the fast average held"], stop_ref=px - 1.2 * a, invalid=_last(f5["ema21"]))
    return None


FUNCS = {"momentum": s_momentum, "breakout": s_breakout, "breakout_retest": s_retest, "trend_continuation": s_trend,
         "mean_reversion": s_meanrev, "range_trading": s_range, "volatility_expansion": s_volexp, "liquidity_sweep": s_sweep,
         "order_book_imbalance": s_book, "volume_anomaly": s_volanom, "relative_strength": s_relstr, "scalp": s_scalp}


# ------------------------------------------------------------------ pre-ranking (cheap) and costs
def rank_score(f15):
    """How interesting a coin is right now, from 15-minute data only: volatility, volume surge, momentum, closeness to a range edge."""
    c = f15["c"]
    if len(c) < 60:
        return 0.0
    a = _last(f15["atr"]) / _last(c) * 100
    vr = min(_last(f15["vr"]), 4)
    mom = abs((_last(c) / float(c.iloc[-5]) - 1) * 100)
    hi, lo = float(f15["h"].iloc[-48:].max()), float(f15["l"].iloc[-48:].min())
    edge = 0.0
    if hi > lo:
        p = (_last(c) - lo) / (hi - lo)
        edge = max(0.0, 0.25 - min(p, 1 - p)) * 4
    return a * 2.0 + vr * 0.5 + mom * 0.8 + edge


def costs_pct(cfg, mcfg, spread_pct=0.0):
    """Round-trip cost in percent of position: both fees, slippage on each fill, and the spread."""
    fee = float(mcfg.get("paper_fee_pct", 0.25)) + float(mcfg.get("paper_sell_fee_pct", 0))
    slip = float(mcfg.get("paper_slippage_pct", cfg.get("paper_slippage_pct", 0.05)))
    return fee * 2 + float(mcfg.get("paper_sell_fee_pct", 0)) + slip * 2 + spread_pct


# ------------------------------------------------------------------ learned statistics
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


_BT = {"t": 0, "v": None}


def backtest_status():
    """{strategy: oos_pass} from the last backtest report, or None if no backtest has been run."""
    if time.time() - _BT["t"] > 300:
        rep = _load("backtest_report.json", None)
        _BT["v"] = None if not rep or rep.get("synthetic") else {k: bool(v.get("oos_pass")) for k, v in (rep.get("strategies") or {}).items()}
        _BT["t"] = time.time()
    return _BT["v"]


def load_stats():
    return _load("quant_stats.json", {"cells": {}, "champion": {}, "events": [], "resolved": []})


def _cell(stats, strategy, regime, variant):
    return stats["cells"].setdefault(f"{strategy}|{regime}|{variant}", {"n": 0, "w": 0, "sum": 0.0, "pos": 0.0, "neg": 0.0, "sq": 0.0, "last": []})


def _add(cell, net):
    cell["n"] += 1
    cell["w"] += net > 0
    cell["sum"] += net
    cell["sq"] += net * net
    cell["pos" if net > 0 else "neg"] += abs(net)
    cell["last"] = (cell["last"] + [round(net, 3)])[-40:]


def _agg(stats, strategy, variant, regime=None):
    out = {"n": 0, "w": 0, "sum": 0.0, "pos": 0.0, "neg": 0.0, "sq": 0.0}
    for k, c in stats["cells"].items():
        s, r, v = k.split("|")
        if s == strategy and v == variant and (regime is None or r == regime):
            for kk in out:
                out[kk] += c[kk]
    return out


def summary(c):
    n = c["n"]
    if not n:
        return {"n": 0, "win": None, "exp": None, "pf": None, "se": None}
    mean = c["sum"] / n
    var = max(c["sq"] / n - mean * mean, 0.0)
    return {"n": n, "win": round(c["w"] / n, 3), "exp": round(mean, 3), "pf": round(c["pos"] / c["neg"], 2) if c["neg"] else None,
            "se": round(math.sqrt(var / n), 3)}


def probability(stats, strategy, regime, variant, quality, rr):
    """P(target hit before stop). Starts at a prior from the signal quality and moves toward what was actually observed
    in this strategy+regime. Returns (p, n_observed, calibrated)."""
    prior = min(0.62, max(0.30, 0.34 + 0.22 * quality)) * (1.0 if rr <= 2.2 else 0.95)
    c = _cell(stats, strategy, regime, variant)
    k = 12.0                                           # prior weight, in observations
    hits, n = c.get("hit", 0), c.get("hn", 0)
    p = (prior * k + hits) / (k + n)
    return p, n, n >= 20


def validation_status(stats, strategy, champion, cfg_q, mode_live):
    s = summary(_agg(stats, strategy, champion))
    nmin = cfg_q["min_validated_n"]
    if s["n"] < nmin:
        return "probation", s
    last = [x for k, c in stats["cells"].items() if k.split("|")[0] == strategy and k.split("|")[2] == champion for x in c["last"]][-30:]
    recent = sum(last) / len(last) if last else 0
    if s["exp"] is not None and s["exp"] > 0 and (s["pf"] or 0) >= 1.15 and recent > -0.05:
        return "validated", s
    if s["exp"] is not None and s["exp"] < -0.1:
        return "suspended", s
    return "probation", s


def regime_blocked(stats, strategy, regime, variant):
    c = _cell(stats, strategy, regime, variant)
    s = summary(c)
    return s["n"] >= 15 and s["exp"] is not None and s["exp"] < -0.12 and (s["pf"] or 0) < 0.9


def select_champions(stats, now_iso):
    """Champion/challenger: a variant takes over only after 40+ forward outcomes beat the champion by a clear margin
    (more than 1 standard error). A champion whose recent results turn clearly negative is replaced by the best positive variant (rollback)."""
    ch = stats["champion"]
    for name in STRATEGIES:
        cur = ch.get(name, "base")
        sm = {v: summary(_agg(stats, name, v)) for v in VARIANTS}
        best, best_s = cur, sm[cur]
        for v, s in sm.items():
            if v == cur or s["n"] < 40 or s["exp"] is None:
                continue
            cs = sm[cur]
            if cs["n"] >= 40 and cs["exp"] is not None:
                margin = s["exp"] - cs["exp"]
                se = math.sqrt((s["se"] or 1) ** 2 + (cs["se"] or 1) ** 2)
                if margin > max(0.1, se) and s["exp"] > 0:
                    if best == cur or s["exp"] > best_s["exp"]:
                        best, best_s = v, s
        if best != cur:
            stats["events"] = (stats["events"] + [{"time": now_iso, "strategy": name, "from": cur, "to": best, "why": "challenger beat champion on forward outcomes"}])[-60:]
            ch[name] = best
            continue
        last = [x for k, c in stats["cells"].items() if k.split("|")[0] == name and k.split("|")[2] == cur for x in c["last"]][-30:]
        if len(last) >= 30 and sum(last) / 30 < -0.2:
            alt = [(v, s) for v, s in sm.items() if v != cur and s["n"] >= 30 and (s["exp"] or -9) > 0]
            if alt:
                v = max(alt, key=lambda t: t[1]["exp"])[0]
                stats["events"] = (stats["events"] + [{"time": now_iso, "strategy": name, "from": cur, "to": v, "why": "rollback: champion's last 30 outcomes averaged below -0.2%"}])[-60:]
                ch[name] = v
    return stats


# ------------------------------------------------------------------ scoring a coin
def evaluate(sym, x, stats, cfg, mcfg, qc):
    """Runs all 12 strategies on one coin. Returns (candidates, notes). Each candidate has an explainable score."""
    prof = PROFILES.get(qc["profile"], PROFILES["balanced"])
    regime = x["regime"]
    price = x["price"]
    a15 = _last(x["f15"]["atr"])
    atr_pct = a15 / price * 100
    cost = costs_pct(cfg, mcfg, x.get("book", {}).get("spread_pct", 0.04) if x.get("book") else 0.04)
    out = []
    for name, fn in FUNCS.items():
        try:
            s = fn(x)
        except Exception:
            s = None
        if not s:
            continue
        fam, k0, rr0, hrs = STRATEGIES[name]
        champ = stats["champion"].get(name, "base")
        variants = {}
        for vn, (km, rm) in VARIANTS.items():
            sd = k0 * km * a15
            if s.get("stop_ref") and vn == "base":
                sd = max(sd * 0.6, min(price - s["stop_ref"], sd * 1.6))
            sd = max(sd, price * 0.0035)                             # never tighter than the noise floor
            rr = rr0 * rm
            variants[vn] = {"stop": round(price - sd, 8), "target": round(price + sd * rr, 8), "stop_pct": round(sd / price * 100, 3), "rr": round(rr, 2)}
        v = variants[champ]
        aff = AFFINITY[name].get(regime, 0.4)
        blocked = regime_blocked(stats, name, regime, champ)
        status, st = validation_status(stats, name, champ, qc, False)
        p, n_obs, calibrated = probability(stats, name, regime, champ, s["quality"], v["rr"])
        t_pct, s_pct = v["stop_pct"] * v["rr"], v["stop_pct"]
        ev = p * t_pct - (1 - p) * s_pct - cost
        s.update({"symbol": sym, "regime": regime, "variant": champ, "variants": variants, "stop": v["stop"], "target": v["target"],
                  "stop_pct": s_pct, "target_pct": round(t_pct, 3), "rr": v["rr"], "horizon_h": hrs, "price": price, "atr_pct": round(atr_pct, 3),
                  "cost_pct": round(cost, 3), "p": round(p, 3), "p_n": n_obs, "calibrated": calibrated, "ev_net_pct": round(ev, 3),
                  "ev_r": round(ev / s_pct, 3), "affinity": aff, "status": status, "bt_pass": (backtest_status() or {}).get(name), "strategy_stats": st, "blocked_in_regime": blocked})
        out.append(s)
    # combine: best signal per family (correlated signals are not counted as independent confirmations),
    # extra families add a bonus only if they point the same way (all long here), with diminishing weight.
    best = {}
    for s in out:
        sc = s["quality"] * s["affinity"]
        s["fit"] = round(sc, 3)
        if s["family"] not in best or sc > best[s["family"]]["fit"]:
            best[s["family"]] = s
    ranked = sorted(best.values(), key=lambda s: -s["ev_net_pct"])
    for s in out:
        s["primary"] = s is ranked[0] if ranked else False
    bonus = 0.0
    if len(ranked) > 1:
        bonus = min(0.12, 0.04 * (len(ranked) - 1))
    for s in ranked[:1]:
        s["confluence"] = [r["strategy"] for r in ranked[1:]]
        s["quality_total"] = round(min(1.0, s["quality"] + bonus), 3)
        s["p"] = round(min(0.8, s["p"] + bonus * 0.5), 3)           # independent families agreeing nudges probability a little
        t_pct, s_pct = s["target_pct"], s["stop_pct"]
        s["ev_net_pct"] = round(s["p"] * t_pct - (1 - s["p"]) * s_pct - s["cost_pct"], 3)
        s["ev_r"] = round(s["ev_net_pct"] / s_pct, 3)
    return out, ranked


def decide(s, prof, live):
    """Applies the profile's rules to a candidate. Returns (take: bool, why_not: [reasons], distance: dict)."""
    why = []
    dist = {}
    if s["blocked_in_regime"]:
        why.append(f"{s['strategy']} has lost money in {s['regime']} markets")
    if s["affinity"] < 0.25:
        why.append(f"{s['strategy']} is not suited to a {s['regime']} market")
    if live and s["status"] != "validated":
        why.append(f"{s['strategy']} is not validated for real money yet ({s['status']})")
    if live and s.get("bt_pass") is False:
        why.append(f"{s['strategy']} did not pass the out-of-sample backtest")
    if s["status"] == "suspended":
        why.append(f"{s['strategy']} is suspended (negative expectancy)")
    q = s.get("quality_total", s["quality"])
    if q < prof["min_quality"]:
        why.append(f"signal quality {q:.2f} below {prof['min_quality']}")
        dist["quality"] = round(prof["min_quality"] - q, 3)
    if s["ev_net_pct"] < prof["min_ev_pct"]:
        why.append(f"expected net return {s['ev_net_pct']:+.2f}% is below the {prof['min_ev_pct']}% needed")
        dist["ev_pct"] = round(prof["min_ev_pct"] - s["ev_net_pct"], 3)
    if s["p"] < prof["min_p"]:
        why.append(f"win probability {s['p'] * 100:.0f}% below {prof['min_p'] * 100:.0f}%")
        dist["p"] = round(prof["min_p"] - s["p"], 3)
    if s["target_pct"] < prof["min_cost_ratio"] * s["cost_pct"]:
        why.append(f"target {s['target_pct']:.2f}% is under {prof['min_cost_ratio']}x the {s['cost_pct']:.2f}% trading cost")
        dist["target_pct"] = round(prof["min_cost_ratio"] * s["cost_pct"] - s["target_pct"], 3)
    return (not why), why, dist


def size_usd(equity, cash, s, prof, mcfg, min_order, status):
    """Risk-based size: lose at most risk_pct of the account if the stop is hit. Probation strategies trade at half size."""
    risk_usd = equity * prof["risk_pct"] / 100 * (0.5 if status == "probation" else 1.0)
    usd = risk_usd / (s["stop_pct"] / 100)
    cap = equity * float(mcfg.get("max_position_pct", 50)) / 100
    usd = min(usd, cap, cash * 0.98)
    if usd < min_order:
        # a small account: allow the exchange minimum only if the loss at the stop stays within double the risk budget
        need = min_order
        if need <= min(cap, cash * 0.98) and need * s["stop_pct"] / 100 <= max(risk_usd * 2.0, equity * 0.03):
            usd = need
        else:
            return 0.0, f"smallest practical order ${min_order:.2f} would risk more than the account allows at a {s['stop_pct']:.2f}% stop"
    return int(usd * 100) / 100, ""


# ------------------------------------------------------------------ outcome journal (every candidate, taken or not)
def record(stats_pending, sym, s, taken, why_not, now_ts, qc):
    """Remember a candidate so we can later check what the market actually did. At most one per coin+strategy per record_gap."""
    key = f"{sym}|{s['strategy']}"
    for p in stats_pending[-200:]:
        if p["k"] == key and now_ts - p["t"] < qc["record_gap_min"] * 60:
            return False
    stats_pending.append({"k": key, "t": now_ts, "sym": sym, "strategy": s["strategy"], "regime": s["regime"], "entry": s["price"],
                          "variants": s["variants"], "hz": s["horizon_h"], "cost": s["cost_pct"], "taken": bool(taken),
                          "why_not": why_not[:3], "q": s["quality"], "ev": s["ev_net_pct"], "p": s["p"]})
    del stats_pending[:-qc["max_pending"]]
    return True


def _secs(df):
    return np.asarray((df.index - pd.Timestamp(0, tz="UTC")).total_seconds())


def _walk(df, t_ts, entry, v, hz, cost):
    """What would this trade have done? Walks forward through candles after the signal. A candle touching both stop and
    target counts as a stop (the pessimistic assumption). Returns (net %, hit_target, exit reason) or None if not finished."""
    idx = _secs(df)
    after = np.where(idx > t_ts)[0]
    if len(after) == 0:
        return None
    for i in after:
        lo, hi = float(df["low"].iloc[i]), float(df["high"].iloc[i])
        if lo <= v["stop"]:
            return (v["stop"] / entry - 1) * 100 - cost, False, "stop"
        if hi >= v["target"]:
            return (v["target"] / entry - 1) * 100 - cost, True, "target"
    last_t = int(idx[after[-1]])
    if last_t - t_ts >= hz * 3600:
        return (float(df["close"].iloc[after[-1]]) / entry - 1) * 100 - cost, False, "time"
    return None


def resolve(stats, pending, get_df, now_ts):
    """Finish pending candidates whose outcome is now known, and add them to the per-strategy statistics."""
    still, done = [], 0
    cache = {}
    for p in pending:
        if now_ts - p["t"] < 15 * 60:
            still.append(p)
            continue
        if p["sym"] not in cache:
            try:
                cache[p["sym"]] = get_df(p["sym"])
            except Exception:
                cache[p["sym"]] = None
        df = cache[p["sym"]]
        if df is None:
            if now_ts - p["t"] < 12 * 3600:
                still.append(p)
            continue
        res = {}
        for vn, v in p["variants"].items():
            r = _walk(df, p["t"], p["entry"], v, p["hz"], p["cost"])
            if r is None:
                break
            res[vn] = r
        if len(res) < len(p["variants"]):
            if now_ts - p["t"] < (p["hz"] + 2) * 3600:
                still.append(p)
            continue
        for vn, (net, hit, why) in res.items():
            c = _cell(stats, p["strategy"], p["regime"], vn)
            _add(c, net)
            c["hit"] = c.get("hit", 0) + int(hit)
            c["hn"] = c.get("hn", 0) + 1
        net_b = res.get(stats["champion"].get(p["strategy"], "base"), res["base"])[0]
        stats["resolved"] = (stats["resolved"] + [{"t": p["t"], "sym": p["sym"], "s": p["strategy"], "r": p["regime"], "net": round(net_b, 3),
                                                   "taken": p["taken"], "why_not": p["why_not"], "ev": p["ev"]}])[-500:]
        done += 1
    return still, done


def missed_and_avoided(stats, days=1.0, now_ts=None):
    now_ts = now_ts or time.time()
    rows = [r for r in stats["resolved"] if now_ts - r["t"] <= days * 86400 and not r["taken"]]
    missed = sorted([r for r in rows if r["net"] > 0], key=lambda r: -r["net"])[:5]
    avoided = [r for r in rows if r["net"] <= 0]
    return {"rejected": len(rows), "missed_wins": len([r for r in rows if r["net"] > 0]), "avoided_losses": len(avoided),
            "net_if_all_taken_pct": round(sum(r["net"] for r in rows), 2), "best_missed": missed}


# ------------------------------------------------------------------ managing open positions
def manage(pos, price, f15, now, min_order, cost_pct):
    """Intelligent exit logic for a quant position. Returns a list of actions:
    ('stop', new_stop), ('sell', reason), ('partial', fraction, reason). Fixed stop/target are still enforced elsewhere."""
    acts = []
    entry, stop = pos["entry_price"], pos["stop"]
    risk = max(pos.get("risk", entry - stop), entry * 0.002)
    high = max(pos.get("high") or entry, price)
    r_now = (price - entry) / risk
    a = _last(f15["atr"]) if f15 is not None else risk / 1.5
    # trailing: once +1R, a chandelier stop 1.3 ATR under the high, never below breakeven + costs
    if r_now >= 1.0:
        be = entry * (1 + cost_pct / 100)
        new = max(stop, be, high - 1.3 * a)
        if new > stop * 1.0005 and new < price:
            acts.append(("stop", new))
    # partial profit: only if both halves stay above the exchange minimum
    if r_now >= 1.0 and not pos.get("partial_done") and pos["qty"] * price / 2 >= min_order * 1.05:
        acts.append(("partial", 0.5, f"taking half off at +{r_now:.1f}R, stop moves to breakeven"))
    if f15 is not None and len(f15["c"]) > 30:
        c, e9, e21, r = _last(f15["c"]), _last(f15["ema9"]), _last(f15["ema21"]), _last(f15["rsi"])
        inv = pos.get("invalid_below")
        if inv and c < inv and r_now < 0.5:
            acts.append(("sell", f"thesis invalid: closed below {inv:.6g} ({pos.get('strategy', '')} setup)"))
        elif r_now > 0.3 and c < e21 and r < 45 and float(f15["rsi"].iloc[-3]) > r:
            acts.append(("sell", f"momentum faded: closed under the 21-average with RSI {r:.0f} while in profit"))
        elif r_now > 0.2 and e9 < e21 and float(f15["ema9"].iloc[-2]) >= float(f15["ema21"].iloc[-2]):
            acts.append(("sell", "trend reversal: fast average crossed under the slow one"))
    hz = pos.get("horizon_h")
    if hz and pos.get("opened"):
        age = (now - datetime.fromisoformat(pos["opened"])).total_seconds() / 3600
        if age >= hz and r_now < 0.8:
            acts.append(("sell", f"time exit: {age:.1f}h held, setup horizon is {hz}h and it has not worked"))
    return acts


# ------------------------------------------------------------------ inactivity diagnostics
def diagnose(scan, stats, last_trade_ts, now_ts, qc, prof_name):
    """Explains inactivity in plain words and tests alternatives on recorded outcomes. Never lowers live standards by itself."""
    idle_h = (now_ts - last_trade_ts) / 3600 if last_trade_ts else None
    out = {"idle_hours": round(idle_h, 1) if idle_h is not None else None, "findings": [], "what_if": [], "triggered": False}
    if idle_h is not None and idle_h < qc["idle_hours"]:
        return out
    out["triggered"] = True
    f = out["findings"]
    if scan["stale"] / max(scan["total"], 1) > 0.3:
        f.append(f"{scan['stale']} of {scan['total']} coins had stale price data, so they were skipped.")
    if scan["scanned"] < 15:
        f.append(f"Only {scan['scanned']} coins were analysed: the coin list or data feed may be too small.")
    else:
        f.append(f"Monitoring enough markets: {scan['scanned']} coins analysed on 15-minute candles.")
    f.append(f"{scan['signals']} setups were detected; {scan['passed']} passed every rule.")
    if scan["reasons"]:
        top = sorted(scan["reasons"].items(), key=lambda kv: -kv[1])[:3]
        f.append("Most common reasons for rejection: " + "; ".join(f"{k} ({v}x)" for k, v in top))
    f.append(f"Market regime: {scan['market_regime']} ({scan['market_regime_why']}).")
    res = [r for r in stats["resolved"] if not r["taken"]]
    if len(res) >= 20:
        for thr in (0.10, 0.0, -0.05):
            sel = [r for r in res if r["ev"] >= thr]
            if len(sel) >= 8:
                out["what_if"].append({"min_ev_pct": thr, "trades": len(sel), "avg_net_pct": round(sum(r["net"] for r in sel) / len(sel), 3),
                                       "win_rate": round(sum(r["net"] > 0 for r in sel) / len(sel), 2)})
        good = [w for w in out["what_if"] if w["avg_net_pct"] > 0.05]
        f.append("Tested on recorded outcomes: " + ("a lower expected-return bar would have been profitable on " + str(good[0]["trades"]) + " past setups (" + f"{good[0]['avg_net_pct']:+.2f}% each), but live standards are only changed by you." if good else "relaxing the entry bar would NOT have been profitable, so waiting is correct."))
    else:
        f.append("Not enough recorded outcomes yet to test relaxed settings (needs 20+).")
    if scan["total_cost_blocked"]:
        f.append(f"{scan['total_cost_blocked']} setups were rejected because trading costs would eat the profit target.")
    f.append(f"Profile in use: {prof_name}. No trade is forced just to meet a quota.")
    return out
