"""How the bot improves over time. The AI models themselves never change, so "learning" here means:

1. Agent scorecards: every vote is journaled and compared with what the price did over the next 7 days.
   The question for each agent is: when it said BUY, did the price do better than average for the
   symbols it looked at? (That difference is its "lift".)
2. Auto-bench: an agent with enough history that is clearly WORSE than chance is dropped from the
   committee until you reinstate it. (Never the risk manager.) Good agents are never "promoted"
   automatically, because chasing past luck is how small accounts get hurt.
3. Lessons: after each closed trade an AI writes a short post-mortem. The last few lessons are shown
   to the risk manager, forecaster and devil's advocate as anecdotes, not rules.

Honest limits: small samples are mostly luck, so nothing here acts before min_samples votes.
"""
import json
import os
from datetime import datetime, timedelta, timezone

from .ledger import STATE

VOTES, STATS, LESSONS = STATE / "votes.json", STATE / "agent_stats.json", STATE / "lessons.json"
HORIZON_DAYS = 7
WIN_MARGIN = 0.3          # % a price must rise to count as a win (about the cost of trading)
KEEP_VOTES, KEEP_LESSONS = 1500, 60
client = None             # set by main.run_mode
cfg = {}


def _rd(p, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def _wr(p, obj):
    STATE.mkdir(exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=1))
    os.replace(tmp, p)


def _on():
    return bool((cfg.get("learning") or {}).get("enabled", True))


def record_votes(mode, sym, price, votes, now=None):
    """Journal one committee meeting about a symbol the bot does not hold."""
    if not _on() or not votes or not price:
        return
    now = now or datetime.now(timezone.utc)
    rows = _rd(VOTES, [])
    rows.append({"time": now.isoformat(timespec="seconds"), "mode": mode, "symbol": sym, "price": float(price),
                 "votes": {r: v["vote"] for r, v in votes.items() if not v.get("error")}, "ret": None})
    _wr(VOTES, rows[-KEEP_VOTES:])


def resolve(price_fn, now=None):
    """Fill in the 7-day outcome of old meetings, then rebuild scorecards and the bench list."""
    if not _on():
        return {}
    now = now or datetime.now(timezone.utc)
    rows, changed, cache = _rd(VOTES, []), False, {}
    for r in rows:
        if r["ret"] is not None or now < datetime.fromisoformat(r["time"]) + timedelta(days=HORIZON_DAYS):
            continue
        k = (r["symbol"], r["mode"])
        if k not in cache:
            try:
                cache[k] = price_fn(*k)
            except Exception:
                cache[k] = None
        if cache[k]:
            r["ret"] = round((cache[k] / r["price"] - 1) * 100, 3)
            changed = True
    if changed:
        _wr(VOTES, rows)
    st = scorecards(rows)
    _wr(STATS, st)
    return st


def scorecards(rows=None):
    rows = _rd(VOTES, []) if rows is None else rows
    lc = cfg.get("learning") or {}
    minn, never = int(lc.get("min_samples", 30)), set(lc.get("never_bench") or [])
    done = [r for r in rows if r["ret"] is not None]
    agents, benched = {}, {}
    roles = {r for x in done for r in x["votes"]}
    for role in roles:
        pop = [x for x in done if role in x["votes"]]                  # meetings where this agent voted
        buys = [x for x in pop if x["votes"][role] == "buy"]
        base_ret = sum(x["ret"] for x in pop) / len(pop)
        base_win = 100 * sum(1 for x in pop if x["ret"] > WIN_MARGIN) / len(pop)
        a = {"meetings": len(pop), "buys": len(buys), "avg_return_all": round(base_ret, 2), "win_rate_all": round(base_win, 1)}
        if buys:
            br = sum(x["ret"] for x in buys) / len(buys)
            bw = 100 * sum(1 for x in buys if x["ret"] > WIN_MARGIN) / len(buys)
            a.update(avg_return_buy=round(br, 2), win_rate_buy=round(bw, 1), lift=round(br - base_ret, 2))
            if (role != "risk" and role not in never and len(buys) >= minn and br < base_ret and bw < base_win - 10):
                benched[role] = (f"over {len(buys)} buy votes its picks gained {br:+.2f}% on average vs {base_ret:+.2f}% for "
                                 f"everything it looked at, and won {bw:.0f}% of the time vs {base_win:.0f}%")
        agents[role] = a
    return {"updated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "scored_meetings": len(done),
            "pending_meetings": len(rows) - len(done), "min_samples": minn, "agents": agents, "benched": benched}


def benched():
    """Roles the committee should skip right now."""
    lc = cfg.get("learning") or {}
    if not _on() or not lc.get("auto_bench", True):
        return set()
    return set(_rd(STATS, {}).get("benched", {}))


# ---------------- lessons ----------------
PM_SYSTEM = (
    "You write a very short post-mortem for a small automated trading bot. You get one closed trade, the "
    "agents' reasoning when it was opened, and how it ended. Decide whether the outcome was clearly "
    "attributable to something specific the team got right or missed (a signal that misled it, a risk it "
    "ignored, a good call). Luck and noise are common: if nothing clear stands out, say so. "
    'Reply with ONLY JSON: {"lesson": "max 35 words, or \\"no clear lesson\\"", "tag": "win"|"loss"|"flat"}.')


def postmortem(sym, mode, entry, exit_price, pnl, why_open, why_close):
    """One cheap AI call per closed trade. Never raises."""
    lc = cfg.get("learning") or {}
    if not _on() or not lc.get("lessons", True) or client is None:
        return
    try:
        msg = client.messages.create(model=cfg["model"], max_tokens=200, system=PM_SYSTEM, messages=[{
            "role": "user", "content": json.dumps({"symbol": sym, "asset_class": mode, "entry_price": round(entry, 4),
                                                   "exit_price": round(exit_price, 4), "pnl_usd": round(pnl, 2),
                                                   "why_opened": str(why_open)[:500], "why_closed": str(why_close)[:200]})}])
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        d = json.loads(text[text.index("{"):text.rindex("}") + 1])
        lesson = str(d.get("lesson", "")).strip()[:300]
        if not lesson or "no clear lesson" in lesson.lower():
            return
        rows = _rd(LESSONS, [])
        rows.append({"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "symbol": sym, "mode": mode,
                     "pnl_usd": round(pnl, 2), "lesson": lesson})
        _wr(LESSONS, rows[-KEEP_LESSONS:])
    except Exception as e:
        print(f"post-mortem skipped: {type(e).__name__}: {e}")


def recent_lessons(n=6):
    if not _on():
        return []
    return [{"symbol": r["symbol"], "result_usd": r["pnl_usd"], "lesson": r["lesson"]} for r in _rd(LESSONS, [])[-n:]]
