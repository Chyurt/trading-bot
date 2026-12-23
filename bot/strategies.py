"""Shared trading core: features, strategies, exits and costs.

The SAME functions are used by the research lab (historical data), the shadow book (live data, no money), paper trading
and live trading. If something is not in this file, it is not traded.

Every signal is computed on CLOSED candles only. A signal on candle i can be acted on from candle i+1 onwards.
Spot, long only, no leverage.
"""
import numpy as np
import pandas as pd

VERSION = "2.0"

# Kraken spot, entry tier (30-day volume under $2,500), as published December 2026. Live mode reads your real tier.
FEES = {"maker_fee_pct": 0.40, "taker_fee_pct": 0.80}
# Typical extra cost when crossing the spread, per side, in percent.
DEFAULT_HALF_SPREAD_PCT = 0.05
DEFAULT_SLIP_PCT = 0.05

TIMEFRAMES = {"15m": 15, "1h": 60, "4h": 240}
MIN_BARS = 150        # history needed before a signal is trusted


def fees(mcfg):
    """(maker %, taker %) per side. Older configs only had one number (0.25%), which was too low for Kraken's entry tier."""
    return (float(mcfg.get("maker_fee_pct", FEES["maker_fee_pct"])), float(mcfg.get("taker_fee_pct", FEES["taker_fee_pct"])))


def costs(mcfg, half_spread_pct=None):
    mk, tk = fees(mcfg)
    return {"maker": mk, "taker": tk, "half_spread": DEFAULT_HALF_SPREAD_PCT if half_spread_pct is None else float(half_spread_pct),
            "slip": float(mcfg.get("slip_pct", DEFAULT_SLIP_PCT))}


def round_trip(c, entry="maker"):
    """Everything a normal trade pays, in percent: resting-order entry (or market entry) and a market exit."""
    e = c["maker"] if entry == "maker" else c["taker"] + c["half_spread"] + c["slip"]
    return e + c["taker"] + c["half_spread"] + c["slip"]


# ------------------------------------------------------------------ features (all causal)
def _ema(x, n):
    return x.ewm(span=n, adjust=False).mean()


def _rank(x, n):
    return x.rolling(n, min_periods=n // 2).rank(pct=True)


def features(df, btc=None):
    """df: open/high/low/close/volume with a UTC time index, closed candles only. Returns a DataFrame, one row per candle."""
    o, h, l, c, v = (df[k].astype(float) for k in ("open", "high", "low", "close", "volume"))
    pc = c.shift()
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    f = pd.DataFrame(index=df.index)
    f["close"] = c
    f["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    f["atr_pct"] = f["atr"] / c * 100
    f["atr_rank"] = _rank(f["atr_pct"], 120)
    e20, e50, e100 = _ema(c, 20), _ema(c, 50), _ema(c, 100)
    f["ema20"], f["ema50"] = e20, e50
    f["slope20"] = (e20 / e20.shift(5) - 1) * 100 / f["atr_pct"]
    f["trend"] = (e20 - e100) / f["atr"]
    for n in (1, 4, 12, 48):
        f[f"ret{n}"] = (c / c.shift(n) - 1) * 100 / (f["atr_pct"] * np.sqrt(n))      # moves measured in units of normal volatility
    tp = (h + l + c) / 3
    vv = v.rolling(48, min_periods=24).sum().replace(0, np.nan)
    vwap = (tp * v).rolling(48, min_periods=24).sum() / vv
    f["vwap_dev"] = (c - vwap) / f["atr"]
    m, s = c.rolling(48).mean(), c.rolling(48).std()
    f["z48"] = (c - m) / s.replace(0, np.nan)
    f["mean48"] = m
    bw = 4 * c.rolling(20).std() / c.rolling(20).mean()
    f["bw_rank"] = _rank(bw, 120)
    f["squeezed"] = f["bw_rank"].rolling(10).min()
    vm = v.shift().rolling(48, min_periods=24).median().replace(0, np.nan)
    f["rvol"] = (v / vm).clip(upper=50)
    f["don20"], f["don55"] = h.shift().rolling(20).max(), h.shift().rolling(55).max()
    f["clv"] = ((c - l) / (h - l).replace(0, np.nan)).fillna(0.5)                      # 1 = closed at the high
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    f["rsi"] = (100 - 100 / (1 + up / dn.replace(0, np.nan))).fillna(50)
    f["eff"] = (c - c.shift(20)).abs() / d.abs().rolling(20).sum().replace(0, np.nan)  # 1 = straight line, 0 = noise
    r = c.pct_change()
    f["autocorr"] = r.rolling(60).corr(r.shift())
    f["low3"] = l.rolling(3).min()
    f["up_bar"] = (c > o).astype(float)
    f["dollar_vol"] = (c * v).rolling(48, min_periods=12).mean()
    if btc is not None:
        b = btc["close"].reindex(df.index).ffill()
        br = b.pct_change()
        for n in (4, 48):
            f[f"rs{n}"] = f[f"ret{n}"] - ((b / b.shift(n) - 1) * 100 / (f["atr_pct"] * np.sqrt(n)))
        f["btc_ret12"] = (b / b.shift(12) - 1) * 100
        be20, be100 = _ema(b, 20), _ema(b, 100)
        f["btc_trend"] = (be20 / be100 - 1) * 100
        f["btc_vol_rank"] = _rank(br.rolling(20).std(), 120)
        f["btc_corr"] = r.rolling(60).corr(br)
    else:
        for k in ("rs4", "rs48", "btc_ret12", "btc_trend", "btc_vol_rank", "btc_corr"):
            f[k] = 0.0
    return f.replace([np.inf, -np.inf], np.nan)


ML_FEATURES = ["atr_pct", "atr_rank", "slope20", "trend", "ret1", "ret4", "ret12", "ret48", "vwap_dev", "z48", "bw_rank", "rvol", "clv", "rsi",
               "eff", "autocorr", "rs4", "rs48", "btc_ret12", "btc_trend", "btc_vol_rank", "btc_corr"]


# ------------------------------------------------------------------ regimes (transparent rules + persistence)
REGIMES = ["bull_strong", "bull_weak", "bear_strong", "bear_weak", "range", "compression", "expansion", "shock"]


def regime_series(f, hold=3):
    """One label per candle. A new regime must persist for `hold` candles before it replaces the old one (no flip-flopping).
    A shock is the exception: it applies immediately."""
    n = len(f)
    tr, eff, ar, bw, r1 = (f[k].fillna(0).to_numpy() for k in ("trend", "eff", "atr_rank", "bw_rank", "ret1"))
    raw = np.full(n, "range", dtype=object)
    raw[(tr > 0.7)] = "bull_weak"
    raw[(tr < -0.7)] = "bear_weak"
    raw[(tr > 1.8) & (eff > 0.25)] = "bull_strong"
    raw[(tr < -1.8) & (eff > 0.25)] = "bear_strong"
    raw[(bw < 0.15) & (ar < 0.35) & (np.abs(tr) <= 1.8)] = "compression"
    raw[(ar > 0.92) & (np.abs(tr) <= 1.8)] = "expansion"
    raw[np.abs(r1) > 5] = "shock"
    out, cur, cand, k = np.empty(n, dtype=object), "range", None, 0
    for i in range(n):
        x = raw[i]
        if x == "shock":
            cur, cand, k = x, None, 0
        elif x == cur:
            cand, k = None, 0
        else:
            k = k + 1 if x == cand else 1
            cand = x
            if k >= hold:
                cur, cand, k = x, None, 0
        out[i] = cur
    return out


# ------------------------------------------------------------------ strategies
# exit: stop distance in ATRs, target as a multiple of the stop (None = no fixed target), trailing distance in ATRs
# (None = no trailing), and the maximum holding time in candles. Every parameter set listed here is counted as one test
# when the lab corrects for having tried many things.
STRATEGIES = {
    "momentum_breakout": {"family": "A momentum", "params": [
        {"rvol": 1.5, "stop": 2.0, "rr": None, "trail": 3.0, "bars": 72}, {"rvol": 2.5, "stop": 2.5, "rr": 3.0, "trail": None, "bars": 48}]},
    "momentum_pullback": {"family": "A momentum", "params": [
        {"trend": 1.5, "stop": 2.0, "rr": None, "trail": 3.0, "bars": 72}, {"trend": 2.5, "stop": 2.0, "rr": 2.5, "trail": None, "bars": 36}]},
    "mean_reversion": {"family": "B mean reversion", "params": [
        {"z": -2.0, "stop": 2.5, "rr": 1.2, "trail": None, "bars": 24}, {"z": -2.7, "stop": 3.0, "rr": 1.0, "trail": None, "bars": 24}]},
    "volatility_breakout": {"family": "C breakout", "params": [
        {"sq": 0.10, "stop": 2.0, "rr": None, "trail": 3.0, "bars": 60}, {"sq": 0.20, "stop": 2.0, "rr": 3.0, "trail": None, "bars": 48}]},
    "relative_strength": {"family": "F rotation", "params": [
        {"rs": 1.5, "stop": 2.5, "rr": None, "trail": 3.5, "bars": 96}, {"rs": 2.5, "stop": 2.5, "rr": 2.5, "trail": None, "bars": 48}]},
}
# D (order flow) needs live order books: it is measured forward by bot/stream.py and never backtested from candles.
# E (statistical arbitrage) needs a short leg: it is disabled because this is a spot, long-only account.


def signal(name, p, f, regime):
    """Boolean array: does this strategy want to buy after each candle?"""
    not_shock = regime != "shock"
    if name == "momentum_breakout":
        s = (f.close > f.don55) & (f.rvol >= p["rvol"]) & (f.clv > 0.6) & (f.slope20 > 0) & (f.rs48 > 0) & (f.close < f.don55 + 1.5 * f.atr)
    elif name == "momentum_pullback":
        s = (f.trend > p["trend"]) & (f.slope20 > 0.1) & (f.low3 <= f.ema20 + 0.2 * f.atr) & (f.close > f.ema20) & (f.up_bar > 0) & (f.eff > 0.15)
    elif name == "mean_reversion":
        s = (f.z48 < p["z"]) & (f.up_bar > 0) & (f.clv > 0.5) & (f.btc_ret12 > -3) & np.isin(regime, ["range", "compression", "bull_weak", "bull_strong", "expansion"])
    elif name == "volatility_breakout":
        s = (f.squeezed <= p["sq"]) & (f.close > f.don20) & (f.rvol >= 1.8) & (f.clv > 0.65)
    elif name == "relative_strength":
        s = (f.rs48 > p["rs"]) & (f.rs4 > 0) & (f.close > f.ema20) & (f.vwap_dev < 4) & (f.rsi < 78) & (f.btc_trend > -2)
    else:
        raise KeyError(name)
    return np.asarray(s.fillna(False) if hasattr(s, "fillna") else s, bool) & not_shock & np.asarray(f.atr > 0)


def plan(entry, atr, p):
    """Stop and target prices for an entry."""
    stop = entry - p["stop"] * atr
    target = entry + p["rr"] * p["stop"] * atr if p["rr"] else None
    return stop, target


def trail_stop(stop, high_since_entry, atr, p):
    """The stop only ever moves up."""
    return max(stop, high_since_entry - p["trail"] * atr) if p.get("trail") else stop


def simulate(o, h, l, c, i, atr, p, cost, entry="maker", latency=1, wait=3, slip_mult=1.0, miss=0.0, rng=None):
    """One trade from a signal on closed candle i. Returns None (never filled / no data) or a dict.

    maker entry: a resting buy order at the signal's closing price. It only counts as filled if the market trades
    THROUGH it (0.02% below) within `wait` candles, so we get filled mostly when price goes against us, as in reality.
    taker entry: market order at the open of the next candle, paying spread and slippage.
    Exits are market orders. If a candle touches both stop and target, the stop is assumed. Gaps fill at the open.
    """
    n = len(c)
    s0 = i + latency
    if s0 >= n:
        return None
    if miss and rng is not None and rng.random() < miss:
        return None
    cross = (cost["half_spread"] + cost["slip"] * slip_mult) / 100
    if entry == "maker":
        lim = c[i]
        for j in range(s0, min(n, s0 + wait)):
            if l[j] < lim * 0.9998:
                px, e = min(lim, o[j]), j
                break
        else:
            return None
        fee_in = cost["maker"]
    else:
        px, e, fee_in = o[s0] * (1 + cross), s0, cost["taker"]
    stop, target = plan(px, atr, p)
    if stop <= 0:
        return None
    hi, mfe, mae, why, x = px, 0.0, 0.0, "time", None
    end = min(n - 1, e + p["bars"])
    for j in range(e, end + 1):
        if j > e and o[j] <= stop:
            x, why = o[j], "stop"
        elif l[j] <= stop:
            x, why = stop, "stop"
        elif target and h[j] >= target and (j > e or entry == "taker"):       # same-candle targets are not credited to resting orders
            x, why = target, "target"
        mae = min(mae, l[j] / px - 1)
        if x is not None:
            break
        mfe = max(mfe, h[j] / px - 1)
        hi = max(hi, h[j]) if j > e or entry == "taker" else hi
        stop = trail_stop(stop, hi, atr, p)
    if x is None:
        if end == n - 1 and e + p["bars"] > n - 1:
            return None                                     # history ended before the trade did
        x = c[j]
    out = x * (1 - cross)
    gross = (x / px - 1) * 100
    net = (out * (1 - cost["taker"] / 100)) / (px * (1 + fee_in / 100)) * 100 - 100
    return {"net": net, "gross": gross, "why": why, "e": e, "x": j, "entry": px, "exit": x, "risk_pct": p["stop"] * atr / px * 100,
            "mfe": mfe * 100, "mae": mae * 100}


def latest_signals(df, btc, tf, with_features=False):
    """What the live bot asks after each closed candle: which strategies fire on the newest one?"""
    f = features(df, btc)
    reg = regime_series(f)
    out = []
    if len(f) < MIN_BARS:
        return out, "unknown", f
    for name, spec in STRATEGIES.items():
        for k, p in enumerate(spec["params"]):
            if signal(name, p, f.tail(1), reg[-1:])[-1]:
                out.append({"key": f"{name}|{tf}|{k}", "strategy": name, "tf": tf, "variant": k, "params": p, "regime": reg[-1],
                            "atr": float(f.atr.iloc[-1]), "close": float(f.close.iloc[-1]), "bar": int(f.index[-1].timestamp())})
    return out, reg[-1], f
