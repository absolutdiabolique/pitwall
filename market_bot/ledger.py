"""A local, simulated wallet. Never touches the real site - purely a JSON file this process owns."""
import json
import os
import time

START_CASH = 1000.0


class Ledger:
    def __init__(self, path):
        self.path = path
        if os.path.exists(path):
            with open(path) as f:
                d = json.load(f)
        else:
            d = {"cash": START_CASH, "positions": {}, "trades": [], "realized_pnl": 0.0,
                 "settled_markets": [], "start_cash": START_CASH, "endgame_done": []}
        self.cash = d["cash"]
        self.positions = d["positions"]            # {market_id: {car: {"shares": n, "cost": coins_paid}}}
        self.trades = d["trades"]
        self.realized_pnl = d["realized_pnl"]
        self.settled_markets = set(d["settled_markets"])
        self.start_cash = d.get("start_cash", START_CASH)
        self.endgame_done = set(d.get("endgame_done", []))   # pole markets already given the endgame buy

    def save(self):
        d = {"cash": self.cash, "positions": self.positions, "trades": self.trades,
             "realized_pnl": self.realized_pnl, "settled_markets": sorted(self.settled_markets),
             "start_cash": self.start_cash, "endgame_done": sorted(self.endgame_done)}
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, self.path)

    def buy(self, market_id, car, shares, price, reason):
        cost = shares * price
        if cost > self.cash:
            shares, cost = self.cash / price, self.cash
        if shares <= 0:
            return
        self.cash -= cost
        pos = self.positions.setdefault(market_id, {}).setdefault(car, {"shares": 0.0, "cost": 0.0})
        pos["shares"] += shares
        pos["cost"] += cost
        self._log("buy", market_id, car, shares, price, reason)

    def sell(self, market_id, car, shares, price, reason):
        pos = self.positions.get(market_id, {}).get(car)
        if not pos or pos["shares"] <= 0:
            return
        shares = min(shares, pos["shares"])
        avg_cost = pos["cost"] / pos["shares"] if pos["shares"] else 0.0
        proceeds = shares * price
        self.cash += proceeds
        self.realized_pnl += proceeds - shares * avg_cost
        pos["shares"] -= shares
        pos["cost"] -= shares * avg_cost
        if pos["shares"] <= 1e-9:
            del self.positions[market_id][car]
            if not self.positions[market_id]:
                del self.positions[market_id]
        self._log("sell", market_id, car, shares, price, reason)

    def settle(self, market_id, winner):
        """Race/pole decided: winning shares pay 1 coin each, everything else in that market pays 0.
        -> True the first time a market is settled, False on any repeat call (already-settled markets
        stay in the site's /api/markets "settled" list forever, so the caller polls them every tick)."""
        if market_id in self.settled_markets:
            return False
        pos = self.positions.pop(market_id, None)
        self.settled_markets.add(market_id)
        if not pos:
            return True
        for car, p in pos.items():
            payout = p["shares"] * (1.0 if car == winner else 0.0)
            self.cash += payout
            self.realized_pnl += payout - p["cost"]
            self._log("settle", market_id, car, p["shares"], 1.0 if car == winner else 0.0,
                       "won" if car == winner else "lost")
        return True

    def void(self, market_id):
        """Market voided: refund whatever was paid in, no gain/loss."""
        if market_id in self.settled_markets:
            return False
        pos = self.positions.pop(market_id, None)
        self.settled_markets.add(market_id)
        if not pos:
            return True
        for car, p in pos.items():
            self.cash += p["cost"]
            self._log("void", market_id, car, p["shares"], 0.0, "voided, refunded")
        return True

    def mark_to_market(self, price_lookup):
        """price_lookup(market_id, car) -> current bid (or None). -> unrealized value of open positions."""
        val = 0.0
        for mid, cars in self.positions.items():
            for car, p in cars.items():
                px = price_lookup(mid, car)
                if px is not None:
                    val += p["shares"] * px
        return val

    def _log(self, action, market_id, car, shares, price, reason):
        self.trades.append({"t": time.time(), "action": action, "market": market_id, "car": car,
                             "shares": round(shares, 3), "price": round(price, 4), "reason": reason})
