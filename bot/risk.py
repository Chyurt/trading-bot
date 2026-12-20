"""Hard-coded safety rules. Plain code, no AI. The agents cannot override these."""


def exit_reason(pos, price):
    if price <= pos["stop"]:
        return "stop-loss"
    if price >= pos["take_profit"]:
        return "take-profit"
    return None


def daily_loss_hit(cfg, equity, day_start):
    return day_start > 0 and equity <= day_start * (1 - cfg["daily_loss_limit_pct"] / 100)


def trade_limit_hit(cfg, ledger):
    return ledger.d.get("trades_today", 0) >= cfg["max_trades_per_day"]


def size_buy(cfg, mcfg, ledger, equity, size_pct, account_cash):
    """Returns (usd_to_spend, reason_if_rejected). Never exceeds max_position_pct."""
    if len(ledger.d["positions"]) >= mcfg["max_open_positions"]:
        return 0.0, "max open positions reached"
    cap = float(mcfg["max_position_pct"])
    min_order = float(mcfg.get("min_order_usd", cfg["min_order_usd"]))
    try:
        pct = float(size_pct) if size_pct is not None else cap
    except (TypeError, ValueError):
        pct = cap
    pct = min(max(pct, 1.0), cap)
    wanted = equity * pct / 100
    biggest_allowed = equity * cap / 100
    reserve = equity * cfg["min_cash_reserve_pct"] / 100
    spendable = ledger.d["cash"] - reserve
    if account_cash is not None:
        spendable = min(spendable, account_cash)
    # The broker has a minimum order. Lift a too-small order up to it, but only
    # inside the position cap and cash reserve; otherwise skip the trade.
    if wanted < min_order <= min(biggest_allowed, spendable):
        wanted = min_order
    usd = int(min(wanted, biggest_allowed, spendable) * 100) / 100
    if usd < min_order:
        return 0.0, (f"order would be ${usd:.2f}, below the ${min_order:.2f} minimum "
                     f"(raise the budget or max_position_pct to allow it)")
    return usd, ""
