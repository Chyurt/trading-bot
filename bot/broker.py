"""Practice (paper) broker: simulates fills inside the bot. No account or keys needed.

Orders fill at the live bid or ask; main.py then charges the simulated fees and slippage to the books.
The bot only ever sells the quantity IT bought.
"""
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo


class PaperBroker:
    def __init__(self, market):
        self.market = market

    def market_open(self):
        t = datetime.now(ZoneInfo("America/New_York"))
        return t.weekday() < 5 and dtime(9, 30) <= t.time() < dtime(16, 0)

    def _px(self, symbol, mode, side):
        """Crypto fills at the real ask when buying and the real bid when selling, not at the last traded price."""
        if mode == "crypto" and hasattr(self.market, "quote"):
            q = self.market.quote(symbol)
            if q:
                return float(q[side])
        return float(self.market.price(symbol, mode))

    def cash(self):
        return None

    def buy(self, symbol, mode, usd):
        px = self._px(symbol, mode, 1)
        if px <= 0:
            return None
        return px, usd / px

    def sell(self, symbol, qty):
        mode = "crypto" if "/" in symbol else "stock"
        return self._px(symbol, mode, 0), qty
