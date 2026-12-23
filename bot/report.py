"""STATUS.md dashboard and the weekly summary."""
import csv

from .ledger import LOGS, iso
from .settings import ROOT


def _perf(led):
    d = led.d
    dep = d["deposits"] or 1
    eq = d["last_equity"] if d["last_equity"] else d["cash"]
    pl = eq - d["deposits"]
    out = {"deposits": d["deposits"], "equity": eq, "pl": pl, "pl_pct": pl / dep * 100, "bench_pct": None}
    b = d.get("bench")
    if b and b.get("last") and b.get("start"):
        out["bench_pct"] = (b["last"] / b["start"] - 1) * 100
        out["bench_sym"] = b["symbol"]
    return out


def _recent_trades(trading, n=8):
    path = LOGS / "trades.csv"
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r["trading"] == trading]
    return rows[-n:][::-1]


def summary_text(trading, ledgers):
    lines = []
    for m, led in ledgers.items():
        p = _perf(led)
        line = (f"{m.upper()}: ${p['equity']:.2f} (put in ${p['deposits']:.2f}, "
                f"{p['pl']:+.2f} / {p['pl_pct']:+.1f}%)")
        if p["bench_pct"] is not None:
            line += f" | just holding {p['bench_sym']}: {p['bench_pct']:+.1f}%"
        lines.append(line)
        for s, pos in led.d["positions"].items():
            lines.append(f"   holding {s}: {pos['qty']:.6g} @ {pos['entry_price']:.2f}")
    return "\n".join(lines) or "No data yet."


def write_status(cfg, trading, ledgers):
    from .agents import active_roles
    n_agents = len(active_roles(cfg))
    live = trading == "live"
    if cfg.get("liquidate_now"):
        state = "SELLING EVERYTHING, then idle (liquidate_now is on)"
    elif cfg.get("paused"):
        state = "PAUSED (no new buys; stop-loss and take-profit still protect open positions)"
    else:
        state = "running"
    md = ["# Trading bot status", "",
          f"- **Updated:** {iso()} UTC",
          f"- **Trading:** {'LIVE - REAL MONEY' if live else 'PAPER (practice money, with simulated fees and slippage)'}",
          f"- **Mode:** {cfg.get('mode')}",
          f"- **State:** {state}",
          f"- **Votes needed to buy:** {int(cfg['agreement_threshold'] * 100)}% of the {n_agents} agents on the committee", "",
          "## Accounts", "",
          "| Mode | Put in | Value now | Profit/loss | Bot % | Just holding % |",
          "|---|---|---|---|---|---|"]
    for m, led in ledgers.items():
        p = _perf(led)
        bench = f"{p['bench_pct']:+.1f}% ({p['bench_sym']})" if p["bench_pct"] is not None else "-"
        md.append(f"| {m} | ${p['deposits']:.2f} | ${p['equity']:.2f} | {p['pl']:+.2f} | "
                  f"{p['pl_pct']:+.1f}% | {bench} |")
    md += ["", "## Open positions", ""]
    any_pos = False
    for m, led in ledgers.items():
        for s, pos in led.d["positions"].items():
            any_pos = True
            md.append(f"- **{s}** ({m}): {pos['qty']:.6g} bought at {pos['entry_price']:.2f}, "
                      f"stop {pos['stop']:.4g}, " + (f"target {pos['take_profit']:.4g}" if pos.get('take_profit') else 'no fixed target'))
    if not any_pos:
        md.append("None right now.")
    md += ["", "## Latest notes", ""]
    for m, led in ledgers.items():
        md.append(f"- {m}: {led.d.get('last_note') or '-'}")
    md += ["", "## Recent trades", ""]
    tr = _recent_trades(trading)
    if tr:
        md += ["| Time | Mode | Symbol | Side | USD | P/L | Why |", "|---|---|---|---|---|---|---|"]
        for r in tr:
            md.append(f"| {r['time'][:16]} | {r['mode']} | {r['symbol']} | {r['side']} | "
                      f"{r['usd']} | {r['pnl_usd']} | {r['reason'][:60].replace('|', '/')} |")
    else:
        md.append("No trades yet. That is normal: the bot only buys when all agents agree.")
    md += ["", "Full history: `logs/trades.csv` (trades) and `logs/decisions.jsonl` (every agent vote and reason).",
           "Help: see `QUICK_REFERENCE.md`."]
    (ROOT / "STATUS.md").write_text("\n".join(md) + "\n", encoding="utf-8")
