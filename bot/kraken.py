"""Live crypto trading on Kraken (the route that works for Canadian residents).

Same interface as broker.Broker, so the rest of the bot does not care which one it talks to.
Decisions use free public Kraken price data (no account); only the orders go to Kraken.

Money: the bot's books are in US dollars. Kraken pairs for Canadians may be quoted in CAD, so every
order is converted with an exchange rate implied by the two prices of the same coin
(Kraken CAD price divided by Kraken USD price). No outside FX service is needed.

Safety: the bot sells only the quantity it bought. Your API key should have ONLY these permissions:
Query funds, Query open orders & trades, Query closed orders & trades, Create & modify orders.
NEVER enable Withdraw funds.
"""
import base64
import hashlib
import hmac
import math
import time
import urllib.parse

import requests

BASE = "https://api.kraken.com"
ALIASES = {"BTC": "XBT", "DOGE": "XDG"}      # Kraken's names for these coins


class KrakenError(Exception):
    pass


class KrakenBroker:
    def __init__(self, key, secret, market, quote="CAD", pair_overrides=None, country="CA"):
        self.key, self.secret, self.market = key, secret, market
        self.quote = quote.upper()
        self.over = pair_overrides or {}
        self.country = country
        self._nonce = 0
        self._pairs = None
        self.s = requests.Session()

    # ---------- low level ----------
    def _public(self, path, params=None):
        last = None
        for i in range(3):
            try:
                r = self.s.get(BASE + path, params=params, timeout=15)
                j = r.json()
                if j.get("error"):
                    raise KrakenError("; ".join(j["error"]))
                return j["result"]
            except KrakenError:
                raise
            except Exception as e:
                last = e
                time.sleep(1.5)
        raise KrakenError(f"could not reach Kraken: {type(last).__name__}")

    def _sign(self, path, nonce, postdata):
        sha = hashlib.sha256((nonce + postdata).encode()).digest()
        mac = hmac.new(base64.b64decode(self.secret), path.encode() + sha, hashlib.sha512)
        return base64.b64encode(mac.digest()).decode()

    def _private(self, endpoint, data=None, retries=3):
        path = "/0/private/" + endpoint
        last = None
        for i in range(retries):
            self._nonce = max(self._nonce + 1, int(time.time() * 1000))
            body = dict(data or {})
            body["nonce"] = str(self._nonce)
            post = urllib.parse.urlencode(body)
            try:
                r = self.s.post(BASE + path, data=post, timeout=20, headers={
                    "API-Key": self.key, "API-Sign": self._sign(path, body["nonce"], post),
                    "Content-Type": "application/x-www-form-urlencoded"})
                j = r.json()
            except Exception as e:
                last = e
                if retries == 1:
                    raise
                time.sleep(1.5)
                continue
            if j.get("error"):
                msg = "; ".join(j["error"])
                if "Nonce" in msg and i < retries - 1:
                    continue
                raise KrakenError(msg)
            return j["result"]
        raise KrakenError(f"could not reach Kraken: {type(last).__name__}")

    # ---------- pairs and prices ----------
    def pairs(self):
        """wsname ('XBT/CAD') -> pair info, limited to pairs available in your country."""
        if self._pairs is None:
            try:
                res = self._public("/0/public/AssetPairs", {"country_code": self.country})
            except KrakenError:
                res = self._public("/0/public/AssetPairs")
            self._pairs = {v["wsname"]: dict(v, key=k) for k, v in res.items()
                           if v.get("wsname") and v.get("status", "online") == "online"}
        return self._pairs

    def tradable_symbols(self):
        """Bot-style symbols ('ADA/USD') for every coin you can really trade on Kraken in your account currency."""
        out = set()
        for ws in self.pairs():
            b, q = ws.split("/")
            if q == self.quote:
                out.add({"XBT": "BTC", "XDG": "DOGE"}.get(b, b) + "/USD")
        return out

    def pair(self, symbol):
        """'BTC/USD' (bot symbol) -> Kraken pair info quoted in the configured currency."""
        if symbol in self.over:
            ws = self.over[symbol]
        else:
            b = symbol.split("/")[0].upper()
            ws = f"{ALIASES.get(b, b)}/{self.quote}"
        p = self.pairs().get(ws)
        if not p:
            raise KrakenError(f"{ws} is not tradable for your Kraken account/country. "
                              "Remove that coin from the crypto watchlist or set kraken.pairs.")
        return p

    def _ticker(self, p):
        t = self._public("/0/public/Ticker", {"pair": p["key"]})
        t = next(iter(t.values()))
        return float(t["a"][0]), float(t["b"][0])         # ask, bid

    def rate(self, symbol="BTC/USD"):
        """Quote-currency units per US dollar, implied by Kraken's price vs the Kraken USD price of the same coin."""
        if self.quote == "USD":
            return 1.0
        ask, bid = self._ticker(self.pair(symbol))
        usd = float(self.market.price(symbol, "crypto"))
        if usd <= 0:
            raise KrakenError("no USD reference price")
        r = ((ask + bid) / 2) / usd
        if not 0.5 < r < 3:
            raise KrakenError(f"implied {self.quote}/USD rate {r:.3f} looks wrong; refusing to trade")
        return r

    # ---------- Broker interface ----------
    def market_open(self):
        return True

    def account(self):
        raise NotImplementedError

    def _balances(self):
        return {k: float(v) for k, v in self._private("Balance").items()}

    def _quote_balance(self, bal):
        for code in (f"Z{self.quote}", self.quote):
            if code in bal:
                return bal[code]
        return 0.0

    def cash(self):
        """Spendable money in US dollars (your Kraken quote-currency balance converted)."""
        return self._quote_balance(self._balances()) / self.rate()

    def _wait_closed(self, txid, timeout=45):
        end = time.time() + timeout
        info = {}
        while time.time() < end:
            info = self._private("QueryOrders", {"txid": txid})[txid]
            if info["status"] in ("closed", "canceled", "expired"):
                break
            time.sleep(2)
        else:
            try:
                self._private("CancelOrder", {"txid": txid}, retries=1)
            except Exception:
                pass
            time.sleep(2)
            info = self._private("QueryOrders", {"txid": txid})[txid]
        return info

    def _place(self, side, p, volume, validate=False):
        ref = int(time.time()) % 2_000_000_000
        data = {"pair": p["key"], "type": side, "ordertype": "market",
                "volume": f"{volume:.{int(p['lot_decimals'])}f}", "userref": str(ref)}
        if validate:
            data["validate"] = "true"
            return self._private("AddOrder", data)
        try:
            res = self._private("AddOrder", data, retries=1)      # never retry an order blindly
            return res["txid"][0]
        except KrakenError:
            raise
        except Exception:
            # The request may have reached Kraken even though we got no answer. Look before giving up.
            time.sleep(3)
            for ep, key in (("OpenOrders", "open"), ("ClosedOrders", "closed")):
                try:
                    found = self._private(ep, {"userref": str(ref)})[key]
                    if found:
                        return next(iter(found))
                except Exception:
                    pass
            raise

    def _fill(self, side, symbol, txid, rate):
        info = self._wait_closed(txid)
        vol = float(info.get("vol_exec") or 0)
        if vol <= 0:
            return None
        cost, fee = float(info["cost"]), float(info.get("fee") or 0)
        quote_total = cost + fee if side == "buy" else cost - fee        # fees are part of the price
        return quote_total / vol / rate, vol

    def buy(self, symbol, mode, usd):
        """Returns (effective_price_in_usd, qty) or None."""
        p = self.pair(symbol)
        rate = self.rate(symbol)
        ask, _ = self._ticker(p)
        dec = int(p["lot_decimals"])
        vol = math.floor(usd * rate / ask * 10 ** dec * 0.995) / 10 ** dec      # 0.5% room for price movement and fees
        if vol < float(p.get("ordermin", 0)) or vol * ask < float(p.get("costmin", 0) or 0):
            print(f"{symbol}: order of ${usd:.2f} is below Kraken's minimum ({p.get('ordermin')} coins)")
            return None
        return self._fill("buy", symbol, self._place("buy", p, vol), rate)

    # ---------- resting (maker) orders ----------
    def place_limit(self, symbol, usd, price, expire_s):
        """Post-only buy order that expires by itself. Returns the order id, or None if it is below Kraken's minimum."""
        p = self.pair(symbol)
        rate = self.rate(symbol)
        px = round(price * rate, int(p["pair_decimals"]))
        dec = int(p["lot_decimals"])
        vol = math.floor(usd * rate / px * 10 ** dec) / 10 ** dec
        if vol < float(p.get("ordermin", 0)) or vol * px < float(p.get("costmin", 0) or 0):
            return None
        ref = int(time.time()) % 2_000_000_000
        data = {"pair": p["key"], "type": "buy", "ordertype": "limit", "price": f"{px:.{int(p['pair_decimals'])}f}",
                "volume": f"{vol:.{dec}f}", "oflags": "post", "expiretm": f"+{int(expire_s)}", "userref": str(ref)}
        try:
            return self._private("AddOrder", data, retries=1)["txid"][0]
        except KrakenError as e:
            if "Post only" in str(e):
                return None
            raise
        except Exception:                       # no answer: look for the order before assuming anything
            time.sleep(3)
            for ep, key in (("OpenOrders", "open"), ("ClosedOrders", "closed")):
                found = self._private(ep, {"userref": str(ref)}).get(key)
                if found:
                    return next(iter(found))
            raise

    def limit_status(self, symbol, txid):
        """('open' | 'done', effective price in USD incl. fee, quantity filled so far)."""
        info = self._private("QueryOrders", {"txid": txid})[txid]
        vol = float(info.get("vol_exec") or 0)
        px = (float(info["cost"]) + float(info.get("fee") or 0)) / vol / self.rate(symbol) if vol > 0 else 0.0
        return ("open" if info["status"] in ("open", "pending") else "done"), px, vol

    def cancel(self, txid):
        try:
            self._private("CancelOrder", {"txid": txid}, retries=1)
        except KrakenError as e:
            if "Unknown order" not in str(e):
                raise

    def fee_info(self, symbols):
        """Your account's real fees from Kraken: per coin, plus 30-day volume and what is left to the next tier."""
        keys = {self.pair(s)["key"]: s for s in symbols if s in self.tradable_symbols()}
        r = self._private("TradeVolume", {"pair": ",".join(keys)})
        tk, mk = r.get("fees") or {}, r.get("fees_maker") or {}
        if not tk:
            raise KrakenError("no fee schedule returned")
        by = {keys.get(k, k): [float((mk.get(k) or v)["fee"]), float(v["fee"])] for k, v in tk.items()}
        nxt = next(iter(tk.values())).get("nextvolume")
        vol = float(r.get("volume") or 0)
        return {"maker": max(v[0] for v in by.values()), "taker": max(v[1] for v in by.values()), "pairs": by, "volume": vol, "to_next": max(0.0, float(nxt) - vol) if nxt else None}

    def fee_tier(self, symbol="BTC/USD"):
        """Your account's real (maker %, taker %)."""
        p = self.pair(symbol)
        r = self._private("TradeVolume", {"pair": p["key"]})
        tk, mk = r.get("fees") or {}, r.get("fees_maker") or {}
        t = next(iter(tk.values())) if tk else {}
        m = next(iter(mk.values())) if mk else t
        return float(m["fee"]), float(t["fee"])

    def sell(self, symbol, qty):
        """Sell up to qty. Returns (effective_price_in_usd, qty_sold), None on failure, or "missing"."""
        p = self.pair(symbol)
        held = self._balances().get(p["base"], 0.0)
        if held <= 0:
            return "missing"
        dec = int(p["lot_decimals"])
        q = math.floor(min(qty, held) * 10 ** dec) / 10 ** dec
        if q < float(p.get("ordermin", 0)):
            return None
        rate = self.rate(symbol)
        return self._fill("sell", symbol, self._place("sell", p, q), rate)

    # ---------- for the self-test ----------
    def dry_run(self, symbol):
        """Asks Kraken to validate (not place) a minimum-size buy. Proves the key may trade."""
        p = self.pair(symbol)
        self._place("buy", p, float(p.get("ordermin", 0.0001)), validate=True)
        return p
