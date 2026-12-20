"""Forecast journal: every probability the Forecaster gives is written down and later scored
against what the price actually did. That is how you (and the Forecaster) find out whether its
predictions are any good, instead of trusting a feeling."""
import json
import os
from datetime import datetime, timedelta, timezone

from .ledger import STATE

FILE = STATE / "forecasts.json"
STATS = STATE / "forecast_stats.json"
KEEP = 600


def _load():
    try:
        return json.loads(FILE.read_text())
    except Exception:
        return []


def _save(path, obj):
    STATE.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=1))
    os.replace(tmp, path)


def record(mode, sym, price, vote, now=None):
    """Log one forecast. vote is the Forecaster's result dict (needs p_up)."""
    p = vote.get("p_up")
    if p is None or not price or vote.get("error"):
        return
    now = now or datetime.now(timezone.utc)
    days = int(max(1, min(30, vote.get("horizon_days") or 7)))
    rows = _load()
    rows.append({"id": f"{now.isoformat()}|{sym}", "time": now.isoformat(timespec="seconds"), "mode": mode,
                 "symbol": sym, "p_up": float(p), "horizon_days": days, "price": float(price),
                 "reason": str(vote.get("reason", ""))[:200], "resolved": None})
    _save(FILE, rows[-KEEP:])


def resolve(price_fn, now=None):
    """Score forecasts whose horizon has passed. price_fn(symbol, mode) -> price or None."""
    now = now or datetime.now(timezone.utc)
    rows, changed = _load(), False
    for r in rows:
        if r["resolved"] is not None:
            continue
        due = datetime.fromisoformat(r["time"]) + timedelta(days=r["horizon_days"])
        if now < due:
            continue
        try:
            px = price_fn(r["symbol"], r["mode"])
        except Exception:
            px = None
        if not px:
            continue
        ret = (px / r["price"] - 1) * 100
        up = 1 if ret > 0 else 0
        r["resolved"] = {"price": round(float(px), 4), "return_pct": round(ret, 2), "went_up": up,
                         "brier": round((r["p_up"] / 100 - up) ** 2, 4)}
        changed = True
    if changed:
        _save(FILE, rows)
    st = stats(rows)
    _save(STATS, st)
    return st


def stats(rows=None):
    rows = _load() if rows is None else rows
    done = [r for r in rows if r["resolved"]]
    out = {"updated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "pending": len(rows) - len(done),
           "scored": len(done), "hit_rate": None, "brier": None, "coin_flip_brier": 0.25, "up_rate": None,
           "avg_return_when_confident": None, "recent": []}
    if done:
        hits = sum(1 for r in done if (r["p_up"] >= 50) == bool(r["resolved"]["went_up"]))
        out["hit_rate"] = round(100 * hits / len(done), 1)
        out["brier"] = round(sum(r["resolved"]["brier"] for r in done) / len(done), 3)
        out["up_rate"] = round(100 * sum(r["resolved"]["went_up"] for r in done) / len(done), 1)
        conf = [r["resolved"]["return_pct"] for r in done if r["p_up"] >= 60]
        out["avg_return_when_confident"] = round(sum(conf) / len(conf), 2) if conf else None
        out["recent"] = [{"symbol": r["symbol"], "p_up": r["p_up"], "return_pct": r["resolved"]["return_pct"],
                          "time": r["time"]} for r in done[-8:]]
    return out


def track_record():
    """Short summary handed back to the Forecaster so it can calibrate itself."""
    try:
        s = json.loads(STATS.read_text())
    except Exception:
        return {"note": "no scored forecasts yet"}
    if not s.get("scored"):
        return {"note": "no scored forecasts yet", "pending": s.get("pending")}
    return {k: s[k] for k in ("scored", "hit_rate", "brier", "coin_flip_brier", "up_rate", "avg_return_when_confident")}
