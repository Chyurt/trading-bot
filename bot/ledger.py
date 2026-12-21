"""Virtual account per mode (so 3 modes can each have their own $20) + logs."""
import csv
import json
from datetime import datetime, timezone

from .settings import ROOT

STATE = ROOT / "state"
LOGS = ROOT / "logs"


def now():
    return datetime.now(timezone.utc)


def iso(dt=None):
    return (dt or now()).isoformat(timespec="seconds")


def parse(s):
    return datetime.fromisoformat(s)


class Ledger:
    def __init__(self, mode, trading):
        STATE.mkdir(exist_ok=True)
        self.mode, self.trading = mode, trading
        self.path = STATE / f"ledger_{trading}_{mode}.json"
        if self.path.exists():
            self.d = json.loads(self.path.read_text())
        else:
            self.d = {"mode": mode, "trading": trading, "created": iso(),
                      "deposits": 0.0, "cash": 0.0, "positions": {},
                      "day": None, "day_start_equity": 0.0, "trades_today": 0,
                      "last_agent_run": None, "last_equity": 0.0,
                      "last_prices": {}, "bench": None, "last_note": "",
                      "loss_alert_day": None, "agent_alert_day": None,
                      "last_error": "", "last_error_time": None}

    def sync_budget(self, budget):
        """Raising the budget in config.json = adding money. Returns amount added."""
        if budget > self.d["deposits"] + 1e-9:
            add = budget - self.d["deposits"]
            self.d["cash"] += add
            self.d["deposits"] = budget
            return add
        return 0.0

    def equity(self, prices):
        total = self.d["cash"]
        for s, p in self.d["positions"].items():
            total += p["qty"] * prices.get(s, p["entry_price"])
        return total

    def open(self, sym, qty, price, stop, take_profit, cost=None):
        self.d["cash"] -= cost if cost is not None else qty * price
        self.d["positions"][sym] = {"qty": qty, "entry_price": price, "stop": stop,
                                    "take_profit": take_profit, "opened": iso()}

    def close(self, sym, price):
        p = self.d["positions"].pop(sym)
        self.d["cash"] += p["qty"] * price
        return (price - p["entry_price"]) * p["qty"]

    def reduce(self, sym, qty, price):
        """Sell part of a position. Returns profit/loss on the part sold."""
        p = self.d["positions"][sym]
        qty = min(qty, p["qty"])
        p["qty"] -= qty
        self.d["cash"] += qty * price
        return (price - p["entry_price"]) * qty

    def save(self):
        STATE.mkdir(exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, indent=2))
        tmp.replace(self.path)


def log_trade(row):
    LOGS.mkdir(exist_ok=True)
    path = LOGS / "trades.csv"
    new = not path.exists()
    cols = ["time", "trading", "mode", "symbol", "side", "qty", "price", "usd", "pnl_usd", "reason"]
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if new:
            w.writeheader()
        w.writerow({c: row.get(c, "") for c in cols})


def _trim(path, max_bytes, keep_lines):
    """Keep log files small: when a file gets big, keep only its newest lines."""
    try:
        if path.stat().st_size > max_bytes:
            lines = path.read_text(encoding="utf-8").splitlines()
            head = lines[:1] if path.suffix == ".csv" else []
            path.write_text("\n".join(head + lines[-keep_lines:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def log_decision(obj):
    LOGS.mkdir(exist_ok=True)
    path = LOGS / "decisions.jsonl"
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, default=str) + "\n")
    _trim(path, 1_500_000, 1200)


def log_activity(kind, text, **extra):
    """One plain-English line for the dashboard's Live tab: what the bot is looking at and doing right now."""
    LOGS.mkdir(exist_ok=True)
    path = LOGS / "activity.jsonl"
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"time": iso(), "kind": kind, "text": str(text)[:400], **extra}, default=str) + "\n")
    _trim(path, 600_000, 2400)


def log_alert(subject, body):
    """Every alert is also saved here so the dashboard can show an activity feed."""
    LOGS.mkdir(exist_ok=True)
    path = LOGS / "alerts.jsonl"
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"time": iso(), "subject": subject, "body": str(body)[:1500]}) + "\n")
    _trim(path, 400_000, 800)


def log_equity(mode, trading, led):
    """One row per run per mode: feeds the dashboard's value-over-time chart."""
    d = led.d
    if not d.get("last_equity"):
        return
    LOGS.mkdir(exist_ok=True)
    path = LOGS / "equity.csv"
    new = not path.exists()
    b = d.get("bench") or {}
    bench = (b["last"] / b["start"] - 1) * 100 if b.get("start") and b.get("last") else ""
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "trading", "mode", "equity", "deposits", "bench_pct"])
        w.writerow([iso(), trading, mode, round(d["last_equity"], 4), round(d["deposits"], 4),
                    round(bench, 4) if bench != "" else ""])
    _trim(path, 1_200_000, 12000)


def write_heartbeat(**info):
    """state/heartbeat.json: lets the dashboard show 'bot last ran 12 minutes ago'."""
    STATE.mkdir(exist_ok=True)
    (STATE / "heartbeat.json").write_text(json.dumps({"time": iso(), "version": "3.0", **info}, indent=2, default=str))
