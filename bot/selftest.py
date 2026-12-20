"""One-click health check: Actions tab > Trading bot > Run workflow > action: selftest."""
import os
import sys

from . import data, notify, settings


def run():
    rows = []

    def check(name, fn, warn_only=False):
        try:
            rows.append(("PASS", name, fn() or ""))
        except Exception as e:
            rows.append(("WARN" if warn_only else "FAIL", name, f"{type(e).__name__}: {e}"[:220]))

    cfg = {}

    def c_config():
        nonlocal cfg
        cfg = settings.load()
        errs = settings.validate(cfg)
        if errs:
            raise ValueError(" | ".join(errs))
        return f'trading={cfg["trading"]}, mode={cfg["mode"]}'

    check("config.json is valid", c_config)
    if not cfg:
        return _finish(rows)

    trading = cfg["trading"]
    use_k = settings.uses_kraken(cfg)
    broker = None
    market = None
    try:
        market = data.Market()
    except Exception as e:
        rows.append(("FAIL", "Market data client", str(e)[:200]))

    if market:
        for m in settings.active_modes(cfg):
            sym = cfg["modes"][m]["watchlist"][0]

            def c_data(m=m, sym=sym):
                px = market.price(sym, m)
                df = market.bars(sym, m)
                ind = data.indicators(df)
                have200 = "sma200" in ind
                return f"{sym} ${px:,.2f}, {len(df)} daily bars" + ("" if have200 else " (under 200 bars: sma200 unavailable)")

            check(f"Market data ({m}: {sym})", c_data)

            def c_news(m=m, sym=sym):
                n = market.headlines(sym)
                return f"{len(n)} headlines found (0 is fine)"

            check(f"News ({m}: {sym})", c_news, warn_only=True)

    if market and any(m != "crypto" for m in settings.active_modes(cfg)):
        from .broker import PaperBroker

        def c_clock():
            return "US market is open now" if PaperBroker(market).market_open() else "US market is closed now (normal outside trading hours)"
        check("Market clock", c_clock)

    def c_ai():
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise ValueError("secret ANTHROPIC_API_KEY is missing")
        import anthropic
        from .agents import ask
        client = anthropic.Anthropic(max_retries=2, timeout=60.0)
        r = ask(client, cfg["model"], "technical", {"symbol": "TEST", "already_holding": False,
                                                    "indicators": {"note": "connection test, vote hold"}})
        if r.get("error"):
            raise RuntimeError(r["reason"])
        return f'model {cfg["model"]} answered: {r["vote"]}'

    check("AI (Anthropic) works", c_ai)

    def c_macro():
        m = data.macro()
        if not m:
            raise ValueError("no macro data (Yahoo may be blocking). The bot still works without it.")
        return ", ".join(m)

    check("Macro data (VIX etc.)", c_macro, warn_only=True)

    if use_k and market:
        from .kraken import KrakenBroker
        kk, ks = settings.kraken_keys()
        kc = cfg.get("kraken") or {}
        kb = KrakenBroker(kk, ks, market, quote=kc.get("quote", "CAD"), pair_overrides=kc.get("pairs") or {})

        def c_kpairs():
            ok, bad = [], []
            for sym in cfg["modes"]["crypto"]["watchlist"]:
                try:
                    kb.pair(sym)
                    ok.append(sym)
                except Exception as e:
                    bad.append(f"{sym}: {e}")
            if not ok:
                raise ValueError("none of your crypto watchlist coins can be traded on Kraken. " + " | ".join(bad))
            return "tradable on Kraken: " + ", ".join(ok) + (" | NOT tradable: " + "; ".join(bad) if bad else "")
        check("Kraken pairs for your coins", c_kpairs)

        def c_krate():
            r = kb.rate(cfg["modes"]["crypto"]["watchlist"][0])
            return f"1 US dollar is about {r:.4f} {kb.quote} (from Kraken vs Kraken USD prices)"
        check("Currency conversion", c_krate)

        def c_kbal():
            if not kk or not ks:
                raise ValueError("secrets KRAKEN_API_KEY / KRAKEN_API_SECRET are missing")
            return f"Kraken key works. {kb.quote} balance: {kb._quote_balance(kb._balances()):,.2f}"
        check("Kraken API key (balance)", c_kbal)

        def c_kdry():
            p = kb.dry_run(cfg["modes"]["crypto"]["watchlist"][0])
            return f"Kraken accepted a test order for {p['wsname']} (not placed). The key may trade."
        check("Kraken order permission (dry run, no money moves)", c_kdry)

    def c_research():
        from . import research
        ok, bad = research.probe()
        if not ok:
            raise ValueError("no outside research source reachable: " + "; ".join(f"{k}: {v}" for k, v in bad.items()))
        msg = "reachable: " + ", ".join(ok)
        if bad:
            msg += ". Not reachable: " + ", ".join(bad) + " (the agents skip these; free Reddit app keys fix reddit)"
        return msg

    check("Research sources (news, Reddit, SEC)", c_research, warn_only=True)

    def c_scout():
        sc = cfg.get("scout") or {}
        if not sc.get("enabled"):
            return "Scout is turned off in settings"
        if not sc.get("web_search"):
            return "Scout web search is off"
        import anthropic
        client = anthropic.Anthropic(max_retries=1, timeout=60.0)
        client.messages.create(model=cfg["model"], max_tokens=60,
                               tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 1}],
                               messages=[{"role": "user", "content": "Search the web once: what is today's date? Answer in a few words."}])
        return "web search works (costs about 1 cent per search)"

    check("Web search for the Scout", c_scout, warn_only=True)

    def c_alerts():
        ch = notify.channels()
        if not ch:
            raise ValueError("no alert channel configured. Add Telegram or email secrets.")
        return "configured: " + ", ".join(ch)

    check("Alerts configured", c_alerts)
    return _finish(rows)


def _finish(rows):
    lines = [f"{s}  {n}: {d}" for s, n, d in rows]
    bad = [r for r in rows if r[0] == "FAIL"]
    head = "ALL CHECKS PASSED. You are ready." + (" (WARN lines are optional extras.)" if any(r[0] == "WARN" for r in rows) else "") if not bad else f"{len(bad)} CHECK(S) FAILED. Fix these, then run selftest again."
    text = head + "\n\n" + "\n".join(lines)
    print("\n" + text)
    sent = notify.send("Self-test " + ("passed" if not bad else "FAILED"), text)
    if notify.channels() and not sent:
        print("WARNING: alert channel is configured but the test message did not go through.")
        bad.append(("FAIL", "alert delivery", "message not delivered"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(run())
