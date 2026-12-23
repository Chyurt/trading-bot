"""One exit engine for every question: what if the stop, target, trailing, profit lock, partial sale or early exit were different?

Works on many trades at once (rows = trades, columns = candles after entry). The history study and the live virtual portfolios both
use it, so they can't disagree. Assumptions lean pessimistic: a candle that touches stop and target counts as a stop, gaps fill at the
worse opening price, resting orders need the price to trade THROUGH them, and stop exits pay double slippage.
"""
import numpy as np

# profit-lock ladder from the research brief: (net profit reached %, net profit protected %)
LADDER = [(0.5, 0.0), (1.0, 0.25), (1.5, 0.75), (2.0, 1.0), (3.0, 1.75), (4.0, 2.75), (5.0, 3.75), (6.0, 4.75)]
PARTIAL = [(1.5, 0.25), (3.0, 0.25), (5.0, 0.25)]                 # (net profit %, share sold)


def break_even(px, fee_in, fee_out):
    """The price at which the trade has truly paid for itself. Fees in percent, taken in dollars."""
    return px * (1 + fee_in / 100) / (1 - fee_out / 100)


def run(P, cfg, cost):
    """P: o,h,l,c [n x H] from the entry candle on, px [n] fill price, atr [n], fee_in [n] %, resting [n] bool (filled by a waiting order).
    cfg: sl (%), sl_atr, tp (%), tp_atr, tp_r (multiple of the stop), maker_tp, trail (ATRs), trail_after (net %), ladder, partial, cut, stall, bars.
    Returns dict of arrays: net %, gross %, fees %, bars held, why (0 stop, 1 target, 2 time, 3 early exit), mfe %, mae %."""
    o, h, l, c, px, atr = (P[k] for k in ("o", "h", "l", "c", "px", "atr"))
    n, H = o.shape
    T = min(int(cfg.get("bars", H)), H)
    mk, tk = cost["maker"] / 100, cost["taker"] / 100
    cross, slip = (cost["half_spread"] + cost["slip"]) / 100, cost["slip"] / 100
    fin = P["fee_in"] / 100
    dist = px * cfg["sl"] / 100 if cfg.get("sl") else atr * cfg["sl_atr"]
    stop = px - dist
    tgt = (px * (1 + cfg["tp"] / 100) if cfg.get("tp") else px + atr * cfg["tp_atr"] if cfg.get("tp_atr") else px + dist * cfg["tp_r"] if cfg.get("tp_r") else np.full(n, np.inf))
    paid = px * (1 + fin)
    left, got, gross, fees, hi = np.ones(n), np.zeros(n), np.zeros(n), fin * 100 * np.ones(n), px.copy()
    bars, why, lo, top = np.full(n, T), np.full(n, 2), px.copy(), px.copy()
    alive = np.ones(n, bool)
    lock = np.full(n, -np.inf)
    net_at = lambda p: (p * (1 - cross) * (1 - tk) / paid - 1) * 100
    price_for = lambda net: paid * (1 + net / 100) / ((1 - cross) * (1 - tk))
    parts = list(cfg.get("partial") or [])
    pdone = np.zeros((n, len(parts)), bool)

    def close(m, x, f, xc, code, j):
        """Sell what is left of trades m at price x, paying fee f after crossing cost xc."""
        nonlocal alive
        out = x * (1 - xc)
        got[m] += (left * out * (1 - f))[m]
        gross[m] += (left * (x / px - 1) * 100)[m]
        fees[m] += (left * out / px * f * 100)[m]
        bars[m], why[m] = j + 1, code
        alive = alive & ~m
    for j in range(T):
        if not alive.any():
            break
        oj, hj, lj, cj = o[:, j], h[:, j], l[:, j], c[:, j]
        lo = np.where(alive, np.minimum(lo, lj), lo)
        gap = alive & (oj <= stop) if j else np.zeros(n, bool)
        close(gap, oj, tk, cross + slip, 0, j)
        hit = alive & (lj <= stop)
        close(hit, stop, tk, cross + slip, 0, j)
        ok_up = alive & ((j > 0) | ~P["resting"])
        for q, (lvl, share) in enumerate(parts):
            t_ = price_for(lvl)
            m = ok_up & ~pdone[:, q] & (hj > t_ * 1.0002)
            got[m] += (share * t_ * (1 - mk))[m]
            gross[m] += (share * (t_ / px - 1) * 100)[m]
            fees[m] += share * mk * 100
            left[m] -= share
            pdone[m, q] = True
        if cfg.get("maker_tp"):
            close(ok_up & (hj > tgt * 1.0002), tgt, mk, 0.0, 1, j)
        else:
            close(ok_up & (hj >= tgt), tgt, tk, cross, 1, j)
        top = np.where(ok_up, np.maximum(top, hj), top)
        hi = np.where(ok_up, np.maximum(hi, hj), hi)
        if cfg.get("cut"):                                      # thesis broken: down 0.5% and closing under the last three lows
            if j >= 1:
                pl = l[:, max(0, j - 3):j].min(1)
                close(alive & (cj <= px * 0.995) & (cj < pl), cj, tk, cross, 3, j)
        if cfg.get("stall") and j + 1 == cfg["stall"]:          # no progress after this many candles
            close(alive & (hi < px + 0.5 * atr) & (cj < px), cj, tk, cross, 3, j)
        if cfg.get("ladder"):
            pk = net_at(hi)
            for lvl, keep in cfg["ladder"]:
                lock = np.where(pk >= lvl, np.maximum(lock, price_for(keep)), lock)
            stop = np.maximum(stop, np.where(np.isfinite(lock), lock, -np.inf))
        if cfg.get("trail"):
            on = net_at(hi) >= cfg.get("trail_after", -99)
            stop = np.where(on, np.maximum(stop, hi - cfg["trail"] * atr), stop)
        if j == T - 1:
            close(alive.copy(), cj, tk, cross, 2, j)
    return {"net": (got / paid - 1) * 100, "gross": gross, "fees": fees, "bars": bars, "why": why, "mfe": (top / px - 1) * 100, "mae": (lo / px - 1) * 100,
            "risk": dist / px * 100}


def enter(ohlc, sig, atr, how, cost, H):
    """Turn signals (row numbers of finished candles) into fills. how: market | maker | pullback | confirm | adaptive | late1 | late2.
    Signals that never fill are dropped, and reported by the caller: a missed trade earns nothing but costs nothing."""
    o, h, l, c = ohlc
    n = len(c)
    cross = (cost["half_spread"] + cost["slip"]) / 100
    I, E, PX, F, R = [], [], [], [], []
    for i in sig:
        if i + 8 + H >= n:
            continue
        if how in ("market", "late1", "late2"):
            e = i + {"market": 1, "late1": 2, "late2": 3}[how]
            r = (e, o[e] * (1 + cross), cost["taker"], False)
        elif how == "confirm":                                  # wait for the next candle to close above the signal candle's high
            if c[i + 1] <= h[i]:
                continue
            r = (i + 2, o[i + 2] * (1 + cross), cost["taker"], False)
        else:
            lim, wait = (c[i] - 0.5 * atr[i], 6) if how == "pullback" else (c[i], 1 if how == "adaptive" else 3)
            w = np.flatnonzero(l[i + 1:i + 1 + wait] < lim * 0.9998)
            if len(w):
                e = i + 1 + int(w[0])
                r = (e, min(lim, o[e]), cost["maker"], True)
            elif how == "adaptive" and o[i + 2] <= c[i] + 0.25 * atr[i]:      # did not fill: pay up only if the price has not run away
                r = (i + 2, o[i + 2] * (1 + cross), cost["taker"], False)
            else:
                continue
        I.append(i); E.append(r[0]); PX.append(r[1]); F.append(r[2]); R.append(r[3])
    if not I:
        return None
    E = np.array(E)
    ix = E[:, None] + np.arange(H)
    return {"i": np.array(I), "e": E, "px": np.array(PX, float), "fee_in": np.array(F, float), "resting": np.array(R, bool), "atr": atr[np.array(I)].astype(float),
            "o": o[ix], "h": h[ix], "l": l[ix], "c": c[ix]}


def merge(parts):
    parts = [p for p in parts if p]
    return {k: np.concatenate([p[k] for p in parts]) for k in parts[0]} if parts else None
