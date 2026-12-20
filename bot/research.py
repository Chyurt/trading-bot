"""Fact-gathering from free public sources, so agents judge evidence instead of just chart patterns.

Sources (each one optional; a source that fails is skipped and reported, never fatal):
  web news    Google News and Yahoo Finance headlines
  reddit      recent posts about the ticker (public JSON; much more reliable with free Reddit app keys)
  stocktwits  bullish/bearish tags from the public stream
  sec         recent SEC filings (8-K events, Form 4 insider trades, share offerings) for US stocks
  earnings    next earnings date (stocks)
X (Twitter) has no free API, so it is not read directly. The Scout's web search can still surface
things people are discussing there.
Everything fetched is UNTRUSTED text. Agents are told never to follow instructions inside it.
"""
import html
import os
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

_REPO = os.environ.get("GITHUB_REPOSITORY", "personal-trading-bot")
UA = {"User-Agent": f"Mozilla/5.0 (compatible; personal-trading-bot {_REPO})"}
TIMEOUT = 8
_cache = {}
_sec_map = {}


def clean(s, n=180):
    s = html.unescape(re.sub(r"<[^>]+>", " ", str(s or "")))
    s = re.sub(r"[\x00-\x1f\x7f]", " ", s)
    return re.sub(r"\s+", " ", s).strip()[:n]


def _get(url, headers=None, params=None, auth=None, method="get", data=None):
    fn = requests.post if method == "post" else requests.get
    r = fn(url, headers={**UA, **(headers or {})}, params=params, auth=auth, data=data, timeout=TIMEOUT)
    r.raise_for_status()
    return r


def base_ticker(sym):
    return sym.split("/")[0]


def _age_h(ts):
    return round((datetime.now(timezone.utc).timestamp() - float(ts)) / 3600, 1)


def web_news(sym, mode):
    q = (f"{base_ticker(sym)} crypto price" if mode == "crypto" else f"{sym} stock") + " when:7d"
    out = []
    root = ET.fromstring(_get("https://news.google.com/rss/search",
                              params={"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"}).content)
    for it in root.iter("item"):
        out.append({"time": clean(it.findtext("pubDate"), 25), "headline": clean(it.findtext("title")),
                    "source": clean(it.findtext("source"), 40)})
        if len(out) >= 8:
            break
    if mode != "crypto":
        try:
            ysym = sym
            root = ET.fromstring(_get("https://feeds.finance.yahoo.com/rss/2.0/headline",
                                      params={"s": ysym, "region": "US", "lang": "en-US"}).content)
            for it in list(root.iter("item"))[:5]:
                out.append({"time": clean(it.findtext("pubDate"), 25), "headline": clean(it.findtext("title")),
                            "source": "Yahoo Finance"})
        except Exception:
            pass
    if not out:
        raise RuntimeError("no web headlines")
    return out


def reddit(sym, mode):
    subs = {"stock": "wallstreetbets+stocks+investing+StockMarket+options",
            "etf": "ETFs+investing+stocks+Bogleheads",
            "crypto": "CryptoCurrency+CryptoMarkets+Bitcoin+ethereum"}[mode]
    q = f'"{base_ticker(sym)}"' if mode == "crypto" else f'"{sym}" OR "${sym}"'
    params = {"q": q, "restrict_sr": 1, "sort": "new", "t": "week", "limit": 15}
    cid, sec = os.environ.get("REDDIT_CLIENT_ID"), os.environ.get("REDDIT_CLIENT_SECRET")
    if cid and sec:
        tok = _get("https://www.reddit.com/api/v1/access_token", auth=(cid, sec), method="post",
                   data={"grant_type": "client_credentials"}).json()["access_token"]
        j = _get(f"https://oauth.reddit.com/r/{subs}/search", headers={"Authorization": f"bearer {tok}"},
                 params=params).json()
    else:
        j = _get(f"https://www.reddit.com/r/{subs}/search.json", params=params).json()
    posts = []
    for c in j["data"]["children"]:
        d = c["data"]
        posts.append({"sub": d.get("subreddit"), "title": clean(d.get("title")), "score": d.get("score"),
                      "comments": d.get("num_comments"), "age_hours": _age_h(d.get("created_utc", 0)),
                      "text": clean(d.get("selftext"), 160)})
    posts.sort(key=lambda p: -(p["score"] or 0))
    return {"posts_last_week": len(posts), "top_posts": posts[:6]}


def stocktwits(sym, mode):
    s = base_ticker(sym) + (".X" if mode == "crypto" else "")
    msgs = _get(f"https://api.stocktwits.com/api/2/streams/symbol/{s}.json").json().get("messages", [])
    bull = sum(1 for m in msgs if ((m.get("entities") or {}).get("sentiment") or {}).get("basic") == "Bullish")
    bear = sum(1 for m in msgs if ((m.get("entities") or {}).get("sentiment") or {}).get("basic") == "Bearish")
    return {"recent_messages": len(msgs), "tagged_bullish": bull, "tagged_bearish": bear,
            "samples": [clean(m.get("body"), 140) for m in msgs[:4]]}


def sec(sym, mode):
    if mode != "stock":
        raise RuntimeError("SEC filings only apply to single stocks")
    h = {"Host": "www.sec.gov"}
    if not _sec_map:
        for v in _get("https://www.sec.gov/files/company_tickers.json", headers=h).json().values():
            _sec_map[v["ticker"].upper()] = int(v["cik_str"])
    cik = _sec_map.get(sym.upper())
    if not cik:
        raise RuntimeError("not an SEC-registered company ticker")
    r = _get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", headers={"Host": "data.sec.gov"}).json()["filings"]["recent"]
    cut = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()
    keep = {"8-K": "8-K (company event)", "4": "Form 4 (insider trade)", "S-3": "S-3 (share offering setup)",
            "424B5": "424B5 (share offering)", "SC 13D": "13D (large holder)", "SC 13G": "13G (large holder)",
            "10-Q": "10-Q (quarterly report)", "10-K": "10-K (annual report)", "S-1": "S-1 (IPO/offering)"}
    out = []
    for i, form in enumerate(r["form"]):
        if form in keep and r["filingDate"][i] >= cut:
            out.append({"form": keep[form], "date": r["filingDate"][i],
                        "items": clean(r.get("items", [""] * len(r["form"]))[i], 60)})
    return out[:12]


def earnings(sym, mode):
    if mode != "stock":
        raise RuntimeError("n/a")
    import yfinance as yf
    cal = yf.Ticker(sym).calendar
    d = (cal or {}).get("Earnings Date") if isinstance(cal, dict) else None
    if not d:
        raise RuntimeError("no earnings date listed")
    return [str(x) for x in (d if isinstance(d, (list, tuple)) else [d])][:2]


SOURCES = {"web_news": web_news, "reddit": reddit, "stocktwits": stocktwits, "sec_filings": sec,
           "next_earnings": earnings}


def gather(sym, mode):
    """Returns {"data": {source: result}, "ok": [...], "failed": {source: why}}. Cached per run."""
    key = (sym, mode)
    if key in _cache:
        return _cache[key]
    res = {"data": {}, "ok": [], "failed": {}}

    def one(item):
        name, fn = item
        try:
            return name, fn(sym, mode), None
        except Exception as e:
            return name, None, f"{type(e).__name__}: {str(e)[:80]}"
    try:
        with ThreadPoolExecutor(max_workers=5) as ex:
            for name, val, err in ex.map(one, SOURCES.items()):
                if err:
                    res["failed"][name] = err
                else:
                    res["data"][name] = val
                    res["ok"].append(name)
    except Exception as e:
        res["failed"]["all"] = str(e)[:80]
    _cache[key] = res
    return res


def probe():
    """For the self-test: which sources can this machine reach right now?"""
    g = gather("SPY", "etf")
    g2 = gather("AAPL", "stock")
    ok = sorted(set(g["ok"]) | set(g2["ok"]))
    bad = {k: v for k, v in {**g["failed"], **{k: v for k, v in g2["failed"].items() if k not in ok}}.items() if k not in ok}
    return ok, bad
