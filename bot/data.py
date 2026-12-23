"""Market data, news, indicators, fundamentals, macro."""
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import pandas as pd
import requests


def _num(x, nd=2):
    try:
        x = float(x)
        return None if x != x else round(x, nd)
    except Exception:
        return None


KRAKEN = "https://api.kraken.com/0/public"
ALIAS = {"BTC": "XBT", "DOGE": "XDG"}


def kraken_ws(symbol):
    """'BTC/USD' -> Kraken's name 'XBT/USD'."""
    b, q = symbol.upper().split("/")
    return f"{ALIAS.get(b, b)}/{q}"


def kraken_pair(symbol):
    """'BTC/USD' -> 'XBTUSD' (the form Kraken's public endpoints accept)."""
    return kraken_ws(symbol).replace("/", "")


import json as _json
import os as _os
import tempfile as _tempfile
import time as _time

CACHE_DIR = _os.path.join(_tempfile.gettempdir(), "tradingbot_cache")
STABLES = {"EURC", "EURR", "EUROP", "EURI", "TGBP", "AUDD", "AUSD", "USDS", "USDE", "USD1", "USDP", "GUSD", "USDT", "USDC", "DAI", "PYUSD", "TUSD", "USDD", "USDG", "EURT", "EUR", "GBP", "AUD", "CAD", "CHF", "JPY", "USD", "EURQ", "RLUSD", "FDUSD", "USDQ", "UST", "USTC"}
_last_call = [0.0]


def _kget(path, params):
    last = None
    for _ in range(3):
        try:
            gap = 1.1 - (_time.time() - _last_call[0])          # stay under Kraken's public rate limit
            if gap > 0:
                _time.sleep(gap)
            _last_call[0] = _time.time()
            j = requests.get(f"{KRAKEN}/{path}", params=params, timeout=15).json()
            if j.get("error"):
                raise RuntimeError("; ".join(j["error"]))
            return j["result"]
        except Exception as e:
            last = e
    raise RuntimeError(f"Kraken public data unavailable: {last}")


def _unalias(b):
    return {"XBT": "BTC", "XDG": "DOGE"}.get(b, b)


def cache_file(symbol, interval):
    return _os.path.join(CACHE_DIR, symbol.replace("/", "_") + (f"_{interval}" if interval != 1440 else "") + ".json")


class NotLoaded(Exception):
    """History not fetched yet: this check already used its share of slow requests."""


class Market:
    can_budget = True

    """Free price data with no accounts: crypto from Kraken's public API, stocks and ETFs from Yahoo (yfinance)."""

    def __init__(self, *_ignored):
        self._alt = {}          # 'ADA/USD' -> Kraken's pair name
        self._px = {}           # prices fetched in bulk for this check
        self._ba = {}           # best bid and ask, same source
        self.live = {}          # newest snapshot from the live feed, if it is running
        try:
            q = _json.load(open(_os.path.join(CACHE_DIR, "quotes.json")))
            if _time.time() - q["t"] < 30:
                self.live = q
                for s, (b, a, last) in q["q"].items():
                    self._px[s], self._ba[s] = last, (b, a)
        except Exception:
            pass
        _os.makedirs(CACHE_DIR, exist_ok=True)

    def _pair(self, symbol):
        return self._alt.get(symbol) or kraken_pair(symbol)

    def universe(self, size, min_volume_usd, must_have=(), allowed=None):
        """The most traded USD coins on Kraken: [(symbol, 24h dollar volume)], biggest first. One bulk request for prices.
        allowed: optional set of symbols (for example only those you can really trade). Stablecoins and fiat are skipped."""
        res = _kget("AssetPairs", {})
        cand = {}
        for k, v in res.items():
            ws = v.get("wsname") or ""
            if not ws.endswith("/USD") or v.get("status", "online") != "online" or k.endswith(".d"):
                continue
            base = _unalias(ws.split("/")[0])
            if base in STABLES:
                continue
            cand[f"{base}/USD"] = (v["altname"], k)
        self._alt.update({s: a for s, (a, _) in cand.items()})
        out = []
        names = list(cand.items())
        for i in range(0, len(names), 80):
            chunk = names[i:i + 80]
            t = _kget("Ticker", {"pair": ",".join(a for _, (a, _k) in chunk)})
            by_key = {kk: s for s, (a, kk) in chunk}
            by_alt = {a: s for s, (a, kk) in chunk}
            for key, tv in t.items():
                sym = by_key.get(key) or by_alt.get(key)
                if not sym:
                    continue
                px, vol = float(tv["c"][0]), float(tv["v"][1])
                self._px[sym] = px
                bid, ask = float((tv.get("b") or [0])[0]), float((tv.get("a") or [0])[0])
                if 0 < bid <= ask:
                    self._ba[sym] = (bid, ask)
                out.append((sym, px * vol))
        out.sort(key=lambda x: -x[1])
        keep = [(s, v) for s, v in out if v >= min_volume_usd and (allowed is None or s in allowed)][:int(size)]
        have = {s for s, _ in keep}
        for s in must_have:
            if s not in have and s in self._alt:
                keep.append((s, dict(out).get(s, 0.0)))
        return keep

    def bars(self, symbol, mode, days=420, interval=1440, budget=None):
        """Daily bars. 420 calendar days is about 290 trading days, enough for the 200-day average."""
        if mode == "crypto":
            cf = cache_file(symbol, interval)
            ttl = 3600 if interval == 1440 else interval * 60 * 0.8 + (sum(map(ord, symbol)) % 120)    # spread refreshes out
            rows = None
            try:                                                    # reuse recent bars; the live price is patched in by the caller
                if _time.time() - _os.path.getmtime(cf) < ttl:
                    rows = _json.load(open(cf))
            except Exception:
                rows = None
            if rows is None and budget is not None:
                if budget[0] <= 0:
                    raise NotLoaded(symbol)
                budget[0] -= 1
            if rows is None:
                r = _kget("OHLC", {"pair": self._pair(symbol), "interval": interval})
                rows = next(v for k, v in r.items() if k != "last")
                try:
                    _json.dump(rows, open(cf + ".n", "w"))
                    _os.replace(cf + ".n", cf)
                except Exception:
                    pass
            df = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "vwap", "volume", "count"])
            df["t"] = pd.to_datetime(df["t"], unit="s", utc=True)
            df = df.set_index("t")[["open", "high", "low", "close", "volume"]].astype(float)
            if interval == 1440:
                df = df.iloc[:-1] if len(df) > 30 else df      # the last candle is today, still forming
                df = df.tail(max(30, int(days * 0.7)))
        else:
            import yfinance as yf
            h = yf.Ticker(symbol).history(period=f"{max(30, days)}d", auto_adjust=True)
            df = h.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
        if df is None or len(df) == 0:
            raise RuntimeError(f"no price history returned for {symbol}")
        return df

    def depth(self, symbol, within_pct=0.3):
        """Order book snapshot: how much is bid vs offered within a small band around the price, and the spread."""
        r = _kget("Depth", {"pair": self._pair(symbol), "count": 25})
        book = next(iter(r.values()))
        bids = [(float(p), float(v)) for p, v, *_ in book["bids"]]
        asks = [(float(p), float(v)) for p, v, *_ in book["asks"]]
        if not bids or not asks:
            return None
        mid = (bids[0][0] + asks[0][0]) / 2
        band = mid * within_pct / 100
        bv = sum(p * v for p, v in bids if p >= mid - band)
        av = sum(p * v for p, v in asks if p <= mid + band)
        return {"imbalance": round(bv / av, 2) if av > 0 else 9.9, "spread_pct": round((asks[0][0] - bids[0][0]) / mid * 100, 4),
                "bid_usd": round(bv), "ask_usd": round(av)}

    def quote(self, symbol):
        """(bid, ask) or None."""
        if symbol not in self._ba:
            try:
                r = next(iter(_kget("Ticker", {"pair": self._pair(symbol)}).values()))
                self._ba[symbol] = (float(r["b"][0]), float(r["a"][0]))
            except Exception:
                return None
        return self._ba[symbol]

    def price(self, symbol, mode):
        try:
            if mode == "crypto":
                if symbol in self._px:
                    return self._px[symbol]
                r = _kget("Ticker", {"pair": self._pair(symbol)})
                return float(next(iter(r.values()))["c"][0])
            import yfinance as yf
            p = yf.Ticker(symbol).fast_info.get("last_price")
            if p and p == p:
                return float(p)
        except Exception:
            pass
        return float(self.bars(symbol, mode, 10)["close"].iloc[-1])

    def asset_info(self, symbol, mode):
        """For the Scout. Returns {'ok':bool,'why':str,'name':str}. Crypto: must be an online Kraken USD pair."""
        if mode == "crypto":
            try:
                r = _kget("AssetPairs", {"pair": kraken_pair(symbol)})
                v = next(iter(r.values()))
                return {"ok": v.get("status", "online") == "online", "why": "pair is not online", "name": ""}
            except Exception:
                return {"ok": False, "why": "Kraken does not list it", "name": ""}
        try:
            import yfinance as yf
            info = yf.Ticker(symbol).info or {}
        except Exception:
            info = {}
        if not info.get("regularMarketPrice") and not info.get("currentPrice"):
            return {"ok": False, "why": "no listing found", "name": ""}
        qt = str(info.get("quoteType", "")).upper()
        if qt not in ("EQUITY", "ETF"):
            return {"ok": False, "why": f"not a stock or ETF ({qt or 'unknown'})", "name": ""}
        if "OTC" in str(info.get("exchange", "")).upper() or str(info.get("exchange", "")).upper() in ("PNK", "OQB", "OQX"):
            return {"ok": False, "why": "OTC stock", "name": ""}
        return {"ok": True, "why": "", "name": str(info.get("longName") or info.get("shortName") or ""),
                "is_fund": qt == "ETF"}

    def headlines(self, symbol, limit=8):
        try:
            from . import research
            items = research.web_news(symbol, "crypto" if "/" in symbol else "stock")
            return [{"time": i["time"], "headline": i["headline"], "summary": ""} for i in items][:limit]
        except Exception as e:
            print(f"news unavailable for {symbol}: {e}")
            return []


def indicators(df):
    c, h, l, v = df["close"], df["high"], df["low"], df["volume"]
    out = {"last_close": _num(c.iloc[-1], 4)}
    for n in (20, 50, 200):
        if len(c) >= n:
            out[f"sma{n}"] = _num(c.rolling(n).mean().iloc[-1], 4)
    d = c.diff()
    gain = d.clip(lower=0).rolling(14).mean()
    loss = (-d.clip(upper=0)).rolling(14).mean()
    out["rsi14"] = _num(100 - 100 / (1 + gain / loss).iloc[-1], 1)
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    out["atr14_pct"] = _num(tr.rolling(14).mean().iloc[-1] / c.iloc[-1] * 100)
    for n in (5, 20, 60):
        if len(c) > n:
            out[f"return_{n}d_pct"] = _num((c.iloc[-1] / c.iloc[-1 - n] - 1) * 100)
    out["below_period_high_pct"] = _num((c.iloc[-1] / c.max() - 1) * 100)
    if len(v) >= 20 and v.iloc[-20:].mean() > 0:
        out["volume_5d_vs_20d"] = _num(v.iloc[-5:].mean() / v.iloc[-20:].mean())
    return out


def day_features(df, ind, interval=15):
    """Adds day-trading numbers to the usual indicators: moves over 1h, 4h and 24h, and where price sits in its 24h range."""
    per_h = max(1, int(60 / interval))
    c = df["close"]
    for name, n in (("ret_1h_pct", per_h), ("ret_4h_pct", 4 * per_h), ("ret_24h_pct", 24 * per_h)):
        if len(c) > n:
            ind[name] = _num((c.iloc[-1] / c.iloc[-1 - n] - 1) * 100)
    w = df.tail(24 * per_h)
    hi, lo = float(w["high"].max()), float(w["low"].min())
    ind["below_24h_high_pct"] = _num((c.iloc[-1] / hi - 1) * 100)
    ind["above_24h_low_pct"] = _num((c.iloc[-1] / lo - 1) * 100)
    b = interval
    ind["timeframe"] = (f"{b}-minute candles. sma20/sma50/sma200 are averages over 20/50/200 candles ({20 * b / 60:g}h, {50 * b / 60:g}h, "
                        f"{200 * b / 60:g}h). return_5d_pct, return_20d_pct and return_60d_pct are moves over the last 5, 20 and 60 candles "
                        f"(NOT days). volume_5d_vs_20d compares the last 5 candles with the last 20. below_period_high_pct covers the loaded "
                        f"history of about {len(df) * b / 1440:.1f} days.")
    return ind


def day_setup(ind):
    """Free rule: is there a day-trade setup worth convening the AI desk for? Returns (bool, text). Deliberately loose:
    a day trader looks at lots of coins and lets the stop-loss handle the misses."""
    rsi, r1, r4 = ind.get("rsi14"), ind.get("ret_1h_pct"), ind.get("ret_4h_pct")
    vol, atr, close = ind.get("volume_5d_vs_20d") or 0, ind.get("atr14_pct") or 0, ind.get("last_close")
    if atr < 0.15:
        return False, "too quiet to beat trading costs"
    if rsi is not None and rsi <= 42:
        return True, f"dip (RSI {rsi})"
    if r4 is not None and r4 <= -1.5 and (r1 or 0) > -0.5:
        return True, f"down {r4}% in 4h and stabilising"
    if (r1 or 0) >= 0.4 and vol >= 1.2:
        return True, f"momentum ({vol}x volume, +{r1}% in 1h)"
    if close and ind.get("sma20") and r4 is not None and r4 >= 0.8 and close > ind["sma20"] and rsi is not None and rsi < 68:
        return True, f"uptrend, +{r4}% in 4h above its 20-candle average"
    return False, "no dip or momentum setup"


@lru_cache(maxsize=1)
def macro():
    out = {}
    try:
        import yfinance as yf
        for name, t in {"vix": "^VIX", "us10y_yield_pct": "^TNX",
                        "dollar_index": "DX-Y.NYB", "sp500": "^GSPC"}.items():
            h = yf.Ticker(t).history(period="1mo")["Close"].dropna()
            if len(h) > 5:
                out[name] = {"last": _num(h.iloc[-1]), "change_5d_pct": _num((h.iloc[-1] / h.iloc[-6] - 1) * 100)}
    except Exception as e:
        print(f"macro data unavailable: {e}")
    return out


def fundamentals(symbol, mode):
    if mode == "crypto":
        try:
            d = requests.get("https://api.alternative.me/fng/?limit=1", timeout=10).json()["data"][0]
            return {"crypto_fear_greed": {"value": d["value"], "label": d["value_classification"]}}
        except Exception:
            return {}
    try:
        import yfinance as yf
        info = yf.Ticker(symbol).info or {}
        keys = ["longName", "quoteType", "category", "sector", "industry", "marketCap",
                "trailingPE", "forwardPE", "priceToBook", "profitMargins", "revenueGrowth",
                "earningsGrowth", "debtToEquity", "dividendYield", "ytdReturn",
                "netExpenseRatio", "beta"]
        return {k: info[k] for k in keys if info.get(k) is not None}
    except Exception:
        return {}
