"""Loads and validates config.json."""
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODES = ["etf", "stock", "crypto"]


def load():
    try:
        with open(ROOT / "config.json", encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        raise ValueError(
            f"config.json has a typo near line {e.lineno}, column {e.colno}: {e.msg}. "
            "Usually a missing or extra comma, quote or bracket. Undo your last edit to fix it.") from None


def active_modes(cfg):
    m = str(cfg.get("mode", "etf")).lower()
    return list(MODES) if m == "all" else [m]


def _num(v, lo=None, hi=None):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    return (lo is None or v >= lo) and (hi is None or v <= hi)


def validate(cfg):
    errs = []
    trading = cfg.get("trading")
    mode = str(cfg.get("mode", "")).lower()
    if trading not in ("paper", "live"):
        errs.append('"trading" must be "paper" or "live".')
    if mode not in MODES + ["all"]:
        errs.append('"mode" must be "etf", "stock", "crypto" or "all".')
    if trading == "live":
        if mode == "all":
            errs.append('Live trading runs one mode at a time. Set "mode" to etf, stock or crypto.')
        if cfg.get("live_confirmed") is not True:
            errs.append('Live trading is locked. Set "live_confirmed": true in config.json to unlock it.')
        if not _num(cfg.get("live_budget_usd"), 1):
            errs.append('"live_budget_usd" must be a number of at least 1.')
    if trading == "paper" and not _num(cfg.get("paper_budget_usd"), 1):
        errs.append('"paper_budget_usd" must be a number of at least 1.')
    if not _num(cfg.get("agreement_threshold"), 0.5, 1):
        errs.append('"agreement_threshold" must be between 0.5 and 1 (0.9 = 90% of the team).')
    for k, lo, hi in (("sell_agreement_threshold", 0.25, 1), ("min_confidence", 0, 100),
                      ("daily_loss_limit_pct", 0.5, 50), ("min_cash_reserve_pct", 0, 90),
                      ("min_order_usd", 0.01, None), ("max_trades_per_day", 1, 99999),
                      ("paper_slippage_pct", 0, 5)):
        if not _num(cfg.get(k), lo, hi):
            errs.append(f'"{k}" is missing or not a sensible number.')
    ag = cfg.get("agents")
    known = {"regime", "cost", "liquidity", "correlation", "technical", "quant", "fundamentals",
             "macro", "research", "catalyst", "social", "sentiment", "forecaster", "contrarian", "risk"}
    if ag is not None:
        if not isinstance(ag, list) or not all(isinstance(a, str) for a in ag):
            errs.append('"agents" must be a list of agent names in quotes.')
        else:
            unknown = [a for a in ag if a not in known]
            if unknown:
                errs.append(f'Unknown agent name(s): {", ".join(unknown)}.')
            if "risk" not in ag:
                errs.append('"agents" must include "risk" (the risk manager can never be turned off).')
            if len(set(ag)) < 3:
                errs.append('Turn on at least 3 agents so a vote means something.')
    sc = cfg.get("scout")
    if sc is not None:
        if not isinstance(sc, dict):
            errs.append('"scout" must be a block of settings.')
        else:
            for k, lo, hi in (("max_ideas", 1, 10), ("every_hours", 1, 168), ("keep_days", 1, 30), ("max_searches", 1, 20)):
                if not _num(sc.get(k), lo, hi):
                    errs.append(f'"scout.{k}" must be a number from {lo} to {hi}.')
            for k in ("enabled", "web_search"):
                if not isinstance(sc.get(k), bool):
                    errs.append(f'"scout.{k}" must be true or false.')
    if cfg.get("trading") == "live" and str(cfg.get("mode", "")).lower() not in ("crypto", "all"):
        errs.append('Real money runs on Kraken, which is crypto only. Set "mode" to "crypto" (stocks and ETFs are practice-only).')
    kc = cfg.get("kraken")
    if kc is not None:
        if not isinstance(kc, dict) or kc.get("quote", "CAD") not in ("CAD", "USD"):
            errs.append('"kraken.quote" must be "CAD" or "USD" (the currency of the money in your Kraken account).')
        elif not isinstance(kc.get("pairs", {}), dict):
            errs.append('"kraken.pairs" must be a list of coin pairs such as {"BTC/USD": "XBT/CAD"}.')
    lc = cfg.get("learning")
    if lc is not None:
        if not isinstance(lc, dict):
            errs.append('"learning" must be a block of settings.')
        else:
            for k in ("enabled", "auto_bench", "lessons"):
                if not isinstance(lc.get(k), bool):
                    errs.append(f'"learning.{k}" must be true or false.')
            if not _num(lc.get("min_samples"), 10, 500):
                errs.append('"learning.min_samples" must be a number from 10 to 500.')
            nb = lc.get("never_bench", [])
            if not isinstance(nb, list) or not all(a in known for a in nb):
                errs.append('"learning.never_bench" must be a list of agent names.')
    ab = cfg.get("ai_budget")
    if ab is not None and (not isinstance(ab, dict) or not _num(ab.get("calls_per_check", 25), 1, 1000) or not _num(ab.get("calls_per_day", 2500), 1, 100000)):
        errs.append('"ai_budget" needs calls_per_check (1 to 1000) and calls_per_day (1 to 100000).')
    lp = cfg.get("loop")
    if lp is not None:
        if not isinstance(lp, dict) or not _num(lp.get("every_minutes", 5), 1, 60) or not _num(lp.get("run_hours", 5.4), 0.1, 5.8) \
                or not _num(lp.get("commit_every_minutes", 15), 1, 240):
            errs.append('"loop" needs every_minutes (1 to 60), run_hours (up to 5.8) and commit_every_minutes (1 to 240).')
    if not isinstance(cfg.get("model"), str) or not cfg.get("model"):
        errs.append('"model" must be a model name in quotes.')
    if mode in MODES + ["all"]:
        for m in active_modes(cfg):
            mc = cfg.get("modes", {}).get(m)
            if not mc:
                errs.append(f'Missing settings for mode "{m}".')
                continue
            wl = mc.get("watchlist")
            if not isinstance(wl, list) or not wl or not all(isinstance(s, str) and s for s in wl):
                errs.append(f'Mode "{m}": "watchlist" must be a non-empty list of symbols in quotes.')
            elif m == "crypto" and not all("/" in s for s in wl):
                errs.append('Mode "crypto": symbols must look like "BTC/USD".')
            for k, lo, hi in (("max_position_pct", 1, 100), ("max_open_positions", 1, 20),
                              ("stop_loss_pct", 0.2, 50), ("take_profit_pct", 0.2, 200),
                              ("check_every_hours", 0.1, 168)):
                if not _num(mc.get(k), lo, hi):
                    errs.append(f'Mode "{m}": "{k}" is missing or not a sensible number.')
            if m == "crypto":
                if mc.get("engine", "quant") not in ("trend", "quant", "committee"):
                    errs.append('Mode "crypto": "engine" must be "trend", "quant" or "committee".')
                tr = mc.get("trend")
                if tr is not None and (not isinstance(tr, dict) or not _num(tr.get("coins", 5), 1, 20) or not _num(tr.get("vol_target", .5), .05, 1) or not _num(tr.get("min_volume_usd", 1e6), 0) or not _num(tr.get("min_order_usd", 5), 1, 1000)):
                    errs.append('Mode "crypto": "trend" needs coins (1 to 20), vol_target (0.05 to 1), min_volume_usd and min_order_usd.')
                for k in ("maker_fee_pct", "taker_fee_pct"):
                    if k in mc and not _num(mc[k], 0, 5):
                        errs.append(f'Mode "crypto": "{k}" must be between 0 and 5.')
                if not isinstance(mc.get("active_practice", False), bool):
                    errs.append('Mode "crypto": "active_practice" must be true or false.')
                rk = mc.get("risk")
                if rk is not None:
                    from .quant_run import RISK, RISK_LIMITS
                    if not isinstance(rk, dict) or not all(_num(rk.get(k, RISK[k]), lo, hi) for k, (lo, hi) in RISK_LIMITS.items()):
                        errs.append('Mode "crypto": "risk" values are out of range.')
                qq = mc.get("quant")
                if qq is not None:
                    from .quant import PROFILES
                    if not isinstance(qq, dict) or qq.get("profile", "aggressive") not in PROFILES:
                        errs.append('Mode "crypto": quant.profile must be one of ' + ", ".join(PROFILES) + ".")
                if mc.get("style", "day") not in ("day", "swing"):
                    errs.append('Mode "crypto": "style" must be "day" or "swing".')
                dd = mc.get("day")
                if dd is not None and (not isinstance(dd, dict) or not all(_num(dd.get(k, DAY_DEFAULTS[k]), lo, hi) for k, lo, hi in (
                        ("stop_loss_pct", .1, 20), ("take_profit_pct", .1, 50), ("trail_pct", 0, 20), ("trail_arm_pct", 0, 50),
                        ("max_hold_hours", 0, 720), ("min_cost_ratio", 0, 100)))):
                    errs.append('Mode "crypto": "day" needs numbers: stop_loss_pct, take_profit_pct, trail_pct, trail_arm_pct, max_hold_hours, min_cost_ratio.')
                if "universe_size" in mc and not _num(mc["universe_size"], 0, 400):
                    errs.append('Mode "crypto": "universe_size" must be 0 (watchlist only) up to 400.')
                if "universe_min_volume_usd" in mc and not _num(mc["universe_min_volume_usd"], 0):
                    errs.append('Mode "crypto": "universe_min_volume_usd" must be a number.')
            for k in ("paper_fee_pct", "paper_sell_fee_pct", "paper_slippage_pct"):
                if k in mc and not _num(mc[k], 0, 5):
                    errs.append(f'Mode "{m}": "{k}" must be a number from 0 to 5.')
    return errs


DAY_DEFAULTS = {"stop_loss_pct": 1.5, "take_profit_pct": 3.0, "trail_pct": 1.0, "trail_arm_pct": 1.5,
                "max_hold_hours": 8, "min_cost_ratio": 2.5, "interval": 15}


def effective_mode(cfg, m):
    """The mode's settings with the day-trader preset applied (crypto only). Day trading is the default for crypto."""
    mc = dict(cfg["modes"][m])
    if m == "crypto":
        from .strategies import fees
        mc["maker_fee_pct"], mc["taker_fee_pct"] = fees(mc)
        mc["paper_fee_pct"] = mc["taker_fee_pct"]          # market orders pay the taker fee
        mc["paper_slippage_pct"] = float(mc.get("slip_pct", 0.05))
    if m == "crypto" and mc.get("style", "day") == "day":
        mc.update({**DAY_DEFAULTS, **(mc.get("day") or {})})
        mc["day_trading"] = True
    return mc


def uses_kraken(cfg):
    """Real money always goes through Kraken (crypto only)."""
    return cfg.get("trading") == "live"


def kraken_keys():
    return os.environ.get("KRAKEN_API_KEY", "").strip(), os.environ.get("KRAKEN_API_SECRET", "").strip()
