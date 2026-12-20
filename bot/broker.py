"""Practice (paper) broker: simulates fills inside the bot. No account or keys needed.

Orders fill at the live market price; main.py then charges the simulated fees and slippage to the books.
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

    def cash(self):
        return None

    def buy(self, symbol, mode, usd):
        px = float(self.market.price(symbol, mode))
        if px <= 0:
            return None
        return px, usd / px

    def sell(self, symbol, qty):
        mode = "crypto" if "/" in symbol else "stock"
        px = float(self.market.price(symbol, mode))
        return px, qty
