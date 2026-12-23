"""Live market feed over Kraken's public WebSocket (v2). Runs in the background of the always-on job.

What it does
  * keeps candles (15m, 1h, 4h) for every scanned coin up to date, so the bot no longer polls for them
  * keeps full local order books for the busiest coins, verified against Kraken's checksum on every update
  * watches the stop and target of every open position and wakes the bot the moment one is crossed
  * measures order-flow signals (strategy D) against what the price did next, live, because past order books are not available
  * measures its own latency
If the library is missing or the connection is down, the bot falls back to normal requests.
"""
import asyncio
import json
import os
import threading
import time
import zlib
from collections import deque
from datetime import datetime

from . import data, settings

URL = "wss://ws.kraken.com/v2"
STATE = settings.ROOT / "state"
QUOTES = os.path.join(data.CACHE_DIR, "quotes.json")
HORIZONS = [30, 60, 300, 900, 1800, 3600]
SIGNALS = {"imbalance_top": 0.6, "imbalance_10": 0.5, "flow_60s": 0.5, "trade_delta_60s": 0.6, "microprice": 0.6}   # name: "strong" level
SAMPLE_S = 15


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def pct(xs, q):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 3) if xs else None


class Book:
    """Local order book. Prices and sizes keep their original text because the checksum depends on the exact digits."""

    def __init__(self, depth=10):
        self.depth, self.b, self.a, self.ok = depth, {}, {}, False
        self.ofi = 0.0                 # order-flow imbalance since last reset, in coins
        self.added = self.removed = 0.0
        self.top = None

    def apply(self, d, snapshot):
        if snapshot:
            self.b, self.a = {}, {}
        for side, rows in ((self.b, d.get("bids") or []), (self.a, d.get("asks") or [])):
            for r in rows:
                p, q = str(r["price"]), str(r["qty"])
                k, q1 = float(p), float(q)
                q0 = float(side[k][1]) if k in side else 0.0
                if not snapshot:
                    self.added += max(0.0, q1 - q0)
                    self.removed += max(0.0, q0 - q1)
                if q1 == 0:
                    side.pop(k, None)
                else:
                    side[k] = (p, q)
        self.b = dict(sorted(self.b.items(), reverse=True)[:self.depth])
        self.a = dict(sorted(self.a.items())[:self.depth])
        self.ok = self.checksum() == int(d["checksum"]) if "checksum" in d else True
        self._flow(snapshot)
        return self.ok

    def checksum(self):
        dig = lambda s: s.replace(".", "").lstrip("0")
        s = "".join(dig(p) + dig(q) for side in (self.a, self.b) for p, q in list(side.values())[:10])
        return zlib.crc32(s.encode()) & 0xFFFFFFFF

    def _flow(self, reset):
        if not self.a or not self.b:
            self.top = None
            return
        bp, ap = next(iter(self.b)), next(iter(self.a))
        n = (bp, float(self.b[bp][1]), ap, float(self.a[ap][1]))
        o = self.top
        if o and not reset:
            self.ofi += (n[1] if n[0] >= o[0] else 0) - (o[1] if n[0] <= o[0] else 0) - (n[3] if n[2] <= o[2] else 0) + (o[3] if n[2] >= o[2] else 0)
        self.top = n

    def view(self):
        """Mid, spread %, imbalance at the top and over 10 levels (-1..1), microprice lean (-1..1)."""
        if not self.top:
            return None
        bp, bq, ap, aq = self.top
        B, A = sum(float(q) for _, q in self.b.values()), sum(float(q) for _, q in self.a.values())
        mid = (bp + ap) / 2
        micro = (ap * bq + bp * aq) / (bq + aq)
        return {"mid": mid, "spread_pct": (ap - bp) / mid * 100, "imbalance_top": (bq - aq) / (bq + aq), "imbalance_10": (B - A) / (B + A),
                "microprice": (micro - mid) / ((ap - bp) / 2) if ap > bp else 0.0, "bid_usd": B * mid, "ask_usd": A * mid}


class Micro:
    """Scores each order-flow signal against the price move that followed. Totals only, so it stays small."""

    def __init__(self):
        self.path = STATE / "micro_stats.json"
        try:
            self.s = json.loads(self.path.read_text())
        except Exception:
            self.s = {"since": time.time(), "cells": {}}
        self.hist = {}

    def sample(self, sym, t, mid, x):
        q = self.hist.setdefault(sym, deque(maxlen=3600 // SAMPLE_S + 8))
        for h in HORIZONS:
            past = next((r for r in reversed(q) if r[0] <= t - h), None)
            if past and t - h - past[0] < SAMPLE_S * 1.5:
                mv = (mid / past[1] - 1) * 100
                for k, lvl in SIGNALS.items():
                    v = past[2].get(k)
                    if v is None:
                        continue
                    c = self.s["cells"].setdefault(f"{k}|{h}", [0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0.0])
                    c[0] += 1; c[1] += v; c[2] += mv; c[3] += v * v; c[4] += mv * mv; c[5] += v * mv
                    if v >= lvl:
                        c[6] += 1; c[7] += mv
        q.append((t, mid, x))

    def report(self, hurdle):
        out = []
        for key, c in self.s["cells"].items():
            k, h = key.split("|")
            n = c[0]
            if n < 200:
                continue
            vx, vy = c[3] / n - (c[1] / n) ** 2, c[4] / n - (c[2] / n) ** 2
            out.append({"signal": k, "horizon_s": int(h), "samples": n, "independent": max(1, round(n * SAMPLE_S / max(int(h), SAMPLE_S))),
                        "correlation": round((c[5] / n - c[1] * c[2] / n / n) / (vx * vy) ** 0.5, 3) if vx > 0 and vy > 0 else None,
                        "avg_move_after_strong_buy_pct": round(c[7] / c[6], 4) if c[6] else None, "strong_n": c[6], "cost_to_beat_pct": round(hurdle, 2)})
        return sorted(out, key=lambda r: -(r["avg_move_after_strong_buy_pct"] or -9))


class Stream:
    def __init__(self, symbols, book_symbols, wake, hurdle=1.4, connect=None):
        self.symbols, self.book_symbols, self.wake, self.hurdle = list(symbols), list(book_symbols), wake, hurdle
        self.connect = connect
        self.books, self.quotes, self.trades, self.bars = {}, {}, {}, {}
        self.dirty, self.n, self.resyncs, self.reconnects = set(), 0, 0, 0
        self.lat_net, self.lat_proc, self.lat_sig, self.lat_wake = (deque(maxlen=5000) for _ in range(4))
        self.up, self.last_msg, self.err, self.stop_ = False, 0.0, "", False
        self.micro = Micro()
        self.positions, self._pos_t = {}, 0.0
        self.crossed_at = None
        self.flushed = 0
        self.since = {}

    # ---- message handling (pure, so it can be tested without a network)
    def handle(self, raw, now=None):
        """Returns a list of requests to send back (only used to re-sync a broken book)."""
        t0 = time.perf_counter()
        now = now or time.time()
        m = json.loads(raw, parse_float=str)
        ch, reply = m.get("channel"), []
        self.last_msg = now
        if ch in (None, "heartbeat", "status"):
            if m.get("success") is False:
                self.err = str(m.get("error"))[:120]
            return reply
        self.n += 1
        snap = m.get("type") == "snapshot"
        for d in m.get("data") or []:
            s = d.get("symbol")
            if ch == "book":
                b = self.books.setdefault(s, Book())
                if not b.ok and not snap and b.b:
                    continue                                       # waiting for a fresh snapshot
                if not b.apply(d, snap):
                    self.resyncs += 1
                    p = {"channel": "book", "symbol": [s], "depth": 10}
                    reply += [{"method": "unsubscribe", "params": p}, {"method": "subscribe", "params": p}]
                elif d.get("timestamp") and not snap:
                    self.lat_net.append((now - ts(d["timestamp"])) * 1000)
            elif ch == "trade":
                q = self.trades.setdefault(s, deque(maxlen=3000))
                for_t = ts(d["timestamp"])
                q.append((for_t, float(d["price"]), float(d["qty"]) * (1 if d["side"] == "buy" else -1)))
                if not snap:
                    self.check_position(s, float(d["price"]), now)
            elif ch == "ticker":
                self.quotes[s] = (float(d["bid"]), float(d["ask"]), float(d["last"]), now)
                self.check_position(s, float(d["bid"]), now)
            elif ch == "ohlc":
                iv = int(d["interval"])
                k = (s, iv)
                row = [int(ts(d["interval_begin"])), *(str(d[x]) for x in ("open", "high", "low", "close")), str(d.get("vwap", 0)), str(d["volume"]), int(d.get("trades", 0))]
                q = self.bars.setdefault(k, {})
                q[row[0]] = row
                if len(q) > 740:
                    for old in sorted(q)[:-720]:
                        del q[old]
                self.dirty.add(k)
        self.lat_proc.append((time.perf_counter() - t0) * 1000)
        return reply

    def check_position(self, s, px, now):
        p = self.positions.get(s)
        if p and (px <= p[0] or (p[1] and px >= p[1])) and not self.wake.is_set():
            self.crossed_at = now
            self.wake.set()

    # ---- once a second
    def features(self, s, now):
        t0 = time.perf_counter()
        b = self.books.get(s)
        v = b.view() if b and b.ok else None
        if not v:
            return None
        tr = [x for x in self.trades.get(s, ()) if x[0] > now - 60]
        vol = sum(abs(x[2]) for x in tr)
        depth = sum(float(q) for _, q in b.b.values()) + sum(float(q) for _, q in b.a.values())
        v.update(trade_delta_60s=sum(x[2] for x in tr) / vol if vol else 0.0, trades_60s=len(tr), flow_60s=max(-1.0, min(1.0, b.ofi / depth * 2)) if depth else 0.0,
                 cancelled_share=max(0.0, 1 - vol / b.removed) if b.removed else 0.0)
        self.lat_sig.append((time.perf_counter() - t0) * 1000)
        return v

    def read_positions(self):
        out = {}
        for p in STATE.glob("ledger_*_crypto.json"):
            try:
                for s, x in json.loads(p.read_text()).get("positions", {}).items():
                    out[s] = (float(x["stop"]), float(x.get("take_profit") or x.get("maker_tp") or 0) or None)
            except Exception:
                pass
        self.positions = out

    def flush(self, now):
        """Hand the newest candles and quotes to the bot (same cache files it already reads)."""
        if not self.up or now - self.last_msg > 15:
            return
        done = 0
        for (sym, iv), q in self.bars.items():
            # Kraken sends only the newest candles here. The history comes once from a normal request; the feed then keeps it current.
            f = data.cache_file(sym, iv)
            try:
                age = now - os.path.getmtime(f)
                if (sym, iv) not in self.dirty and age < 120:
                    done += iv == 15
                    continue
                rows = json.load(open(f))
            except Exception:
                continue                                           # no history yet
            if not q or not rows or len(rows) < 2:
                continue
            last = int(rows[-1][0])
            if now - age < self.since.get(iv, 0) and min(q) > last + iv * 60:
                continue                                           # the feed was down in between: let a normal request fill the gap
            m = {int(x[0]): x for x in rows}
            m.update(q)
            _write(f, [m[t] for t in sorted(m)[-720:]])
            self.dirty.discard((sym, iv))
            done += iv == 15
        self.flushed = done
        micro = {}
        for s in self.book_symbols:
            v = self.features(s, now)
            if v:
                micro[s] = {k: round(x, 5) if abs(x) < 1e4 else round(x) for k, x in v.items()}
        _write(QUOTES, {"t": now, "q": {s: q[:3] for s, q in self.quotes.items()}, "micro": micro, "health": self.health()})

    def health(self):
        r = lambda d: {"p50": pct(d, .5), "p95": pct(d, .95), "p99": pct(d, .99), "n": len(d)}
        return {"connected": self.up, "messages": self.n, "last_message": self.last_msg, "books": sum(b.ok for b in self.books.values()), "candle_feeds": len(self.bars),
                "book_resyncs": self.resyncs, "reconnects": self.reconnects, "error": self.err,
                "latency_ms": {"market_data_delivery": r(self.lat_net), "message_processing": r(self.lat_proc), "order_flow_features": r(self.lat_sig), "stop_crossed_to_bot_awake": r(self.lat_wake)}}

    def save(self):
        self.micro.path.parent.mkdir(exist_ok=True)
        _write(self.micro.path, self.micro.s)
        _write(STATE / "stream.json", {"t": time.time(), **self.health(), "order_flow": self.micro.report(self.hurdle)})

    # ---- network
    async def _run(self):
        # Kraken allows one candle length per coin on each connection, so 1h and 4h candles get their own
        await asyncio.gather(self._main(), *(self._candles(iv) for iv in (60, 240)))

    async def _candles(self, iv):
        back = 1
        while not self.stop_:
            try:
                async with self._connect() as ws:
                    self.since[iv] = time.time()
                    for i in range(0, len(self.symbols), 50):
                        await ws.send(json.dumps({"method": "subscribe", "params": {"channel": "ohlc", "symbol": self.symbols[i:i + 50], "interval": iv}}))
                        await asyncio.sleep(0.2)
                    async for raw in ws:
                        back = 1
                        self.handle(raw)
                        await asyncio.sleep(0)
                        if self.stop_:
                            return
            except Exception as e:
                self.err = f"{iv}-minute candles: {type(e).__name__}: {str(e)[:80]}"
            for k in [k for k in self.bars if k[1] == iv]:         # don't keep serving candles that stopped updating
                del self.bars[k]
            if self.stop_:
                return
            await asyncio.sleep(back)
            back = min(back * 2, 60)

    def _connect(self):
        if self.connect:
            return self.connect()
        import websockets
        return websockets.connect(URL, max_size=2 ** 25, ping_interval=20, ping_timeout=20)

    def ready(self, wait=45):
        """Wait for live prices before the first check."""
        end = time.time() + wait
        while time.time() < end:
            if len(self.quotes) >= 0.9 * len(self.symbols) and os.path.exists(QUOTES) and time.time() - os.path.getmtime(QUOTES) < 10:
                return True
            time.sleep(0.5)
        return False

    async def _main(self):
        back = 1
        while not self.stop_:
            try:
                async with self._connect() as ws:
                    self.up, self.books, back = True, {}, 1
                    self.since[15] = time.time()
                    for i in range(0, len(self.symbols), 50):
                        part = self.symbols[i:i + 50]
                        subs = [{"channel": "ticker", "symbol": part}] + [{"channel": "ohlc", "symbol": part, "interval": 15}]
                        for p in subs:
                            await ws.send(json.dumps({"method": "subscribe", "params": p}))
                            await asyncio.sleep(0.2)
                    for p in ({"channel": "book", "symbol": self.book_symbols, "depth": 10}, {"channel": "trade", "symbol": self.book_symbols, "snapshot": False}):
                        await ws.send(json.dumps({"method": "subscribe", "params": p}))
                    await asyncio.gather(self._read(ws), self._tick(ws))
            except Exception as e:
                self.err = f"{type(e).__name__}: {str(e)[:100]}"
            self.up = False
            if self.stop_:
                return
            self.reconnects += 1
            await asyncio.sleep(back)
            back = min(back * 2, 60)

    async def _read(self, ws):
        n = 0
        async for raw in ws:
            for r in self.handle(raw):
                await ws.send(json.dumps(r))
            n += 1
            if n % 20 == 0:
                await asyncio.sleep(0)             # a busy feed must not starve the once-a-second work
            if self.stop_:
                break
        raise ConnectionError("feed closed")

    async def _tick(self, ws):
        n = 0
        while not self.stop_:
            await asyncio.sleep(1)
            now, n = time.time(), n + 1
            self.read_positions()
            if self.last_msg and now - self.last_msg > 30:
                raise ConnectionError("no data for 30 seconds")
            if n % SAMPLE_S == 0:
                for s in self.book_symbols:
                    v = self.features(s, now)
                    if v:
                        self.micro.sample(s, now, v["mid"], v)
                        b = self.books[s]
                        b.ofi, b.removed, b.added = b.ofi * 0.75, b.removed * 0.75, b.added * 0.75      # roughly a one-minute memory
            if n % 5 == 0:
                self.flush(now)
        await ws.close()

    def start(self):
        th = threading.Thread(target=lambda: asyncio.run(self._run()), daemon=True)
        th.start()
        return th


def _write(path, obj):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    tmp = f"{path}.w"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def launch(cfg, wake):
    """Start the feed for the current coin list. Returns the Stream, or None when it can't run."""
    try:
        import websockets  # noqa: F401
    except ImportError:
        print("live feed off: the websockets package is not installed")
        return None
    mc = settings.effective_mode(cfg, "crypto")
    m = data.Market()
    uni = [s for s, _ in m.universe(int(mc.get("universe_size", 120) or 0) or 30, float(mc.get("universe_min_volume_usd", 150000)), must_have=mc["watchlist"])]
    from . import strategies as S
    st = Stream(uni, uni[:25], wake, hurdle=S.round_trip(S.costs(mc)))
    st.start()
    print(f"live feed on: {len(uni)} coins, order books for {min(25, len(uni))}")
    return st
