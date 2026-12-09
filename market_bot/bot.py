"""Paper-trading bot for PITWALL's Markets (prediction markets on fake coins).

Read-only against the real site: it never logs in and never places a real order - it just watches the
same public data the site itself uses (the live race feed + /api/markets), recomputes the site's own
win-probability model locally (winprob.py, verified to match the live price within normal update-lag
noise), and trades against a purely local JSON wallet (ledger.py). Nothing here can touch the user's
real account or coins.

Strategy: the deployed model IS the market price, so mirroring it exactly has zero edge (minus the 2c
round-trip spread - a guaranteed small loss). The one concrete, publicly-documented edge is the model's
own self-reported miscalibration (see CALIBRATION in winprob.py): it's measurably overconfident on
favourites. calibrate() remaps the raw probability through that curve; trade only when the calibrated
estimate clears the spread by a margin, so a few ticks of noise don't cause churn.

Usage:
    python3 bot.py              # run continuously, polling every POLL_S seconds
    python3 bot.py --once       # one pass: print current signals, make at most one round of trades, exit
"""
import argparse
import asyncio
import json
import ssl
import sys
import time
import zlib
from pathlib import Path

import certifi
import requests
import websockets

sys.path.insert(0, str(Path(__file__).parent))
import winprob
from ledger import Ledger

API = "https://pyzhost.tailca0a48.ts.net"   # the site moved off Railway - this is the current host (see config.js)
WS_URL = API.replace("https", "wss") + "/api/ws?v=2"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

POLL_S = 5.0                 # how often to re-check markets and (maybe) trade
EDGE_MARGIN = 0.03            # need calibrated edge beyond the spread by at least this much to act
MAX_STAKE_FRAC = 0.08         # at most this fraction of current cash into any one new trade
MIN_TRADE_COINS = 5.0         # don't bother with dust trades

# Caps on cumulative exposure, re-checked every tick so repeated buys into a persistent signal can't
# snowball into one car or one market eating the whole bankroll (see decide_and_trade's docstring).
MAX_POSITION_FRAC = 0.08      # at most this fraction of bankroll ever riding on one (market, car)
MAX_MARKET_EXPOSURE_FRAC = 0.20   # at most this fraction of bankroll ever riding on one whole market

# Pole endgame: with this little time left in qualifying, whoever is currently fastest (provisional
# pole) is very likely to hold it - everyone left has at most one more flying lap. Make one decisive
# buy instead of chasing calibration edge, which is noisy this late. One shot per market (endgame_done)
# so this doesn't turn into the same repeat-every-tick pyramiding the calibration trades did.
POLE_ENDGAME_S = 7 * 60
POLE_ENDGAME_STAKE_FRAC = 0.5
LEDGER_PATH = str(Path(__file__).parent / "ledger.json")
LOG_PATH = str(Path(__file__).parent / "activity.log")

state = {"snap": None, "snap_t": 0.0}


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    with open(LOG_PATH, "a") as f:
        f.write(line + "\n")


async def ws_listener():
    """Keeps state['snap'] fresh with the latest full (type-2, ~1 Hz) race snapshot. Reconnects on drop."""
    while True:
        try:
            async with websockets.connect(WS_URL, max_size=None, ssl=SSL_CTX) as ws:
                log("live feed connected")
                async for msg in ws:
                    if isinstance(msg, bytes) and msg and msg[0] == 2:
                        raw = zlib.decompressobj(-15).decompress(msg[1:])
                        state["snap"] = json.loads(raw)
                        state["snap_t"] = time.time()
        except Exception as e:
            log("live feed dropped (%s), reconnecting in 3s" % e)
            await asyncio.sleep(3)


def fetch_markets():
    r = requests.get(API + "/api/markets", timeout=10)
    r.raise_for_status()
    return r.json()


def model_probs(m, snap, phase):
    entries = [{"name": o["car"], "owner": o["owner"], "api": o["api"]} for o in m["outcomes"]]
    ratings, L = m["info"]["ratings"], m["info"]["L"]
    raw = winprob.market_probs(m["kind"], phase, snap, entries, ratings, L)
    return {car: (p, winprob.calibrate(m["kind"], p)) for car, p in raw.items()}


def bankroll(ledger):
    """cash still free + cost basis of everything currently held - a stable sizing base that doesn't
    shrink just because money moved from cash into open positions."""
    return ledger.cash + sum(p["cost"] for cars in ledger.positions.values() for p in cars.values())


def decide_and_trade(ledger, m, probs):
    """probs: {car: (raw, calibrated)}. Buys/sells against ledger's local wallet only.

    decide_and_trade() re-runs every tick, and as long as an outcome's calibrated edge stays above
    EDGE_MARGIN it kept buying more of it every single tick with no memory of what it already holds.
    On 2026-12-04 that snowballed into positions in 7 of 8 cars in one pole market (up to ~713k shares
    in a single car) - nearly the whole bankroll riding on one market where only one car can pay out.
    It settled almost a total loss. Fix: cap total cost per (market, car) and per market as a fraction
    of bankroll, so no single signal or single market can ever eat more than a bounded slice of it.
    """
    mid = m["id"]
    bank = bankroll(ledger)
    market_cost = sum(p["cost"] for p in ledger.positions.get(mid, {}).values())
    for o in m["outcomes"]:
        if o["out"]:
            continue
        car = o["car"]
        raw, cal = probs.get(car, (o["p"], o["p"]))
        ask, bid = o["ask"], o["bid"]
        pos = ledger.positions.get(mid, {}).get(car, {"shares": 0.0, "cost": 0.0})
        held, held_cost = pos["shares"], pos["cost"]

        buy_edge = cal - ask
        if buy_edge > EDGE_MARGIN:
            room = min(bank * MAX_POSITION_FRAC - held_cost, bank * MAX_MARKET_EXPOSURE_FRAC - market_cost)
            stake = min(ledger.cash * MAX_STAKE_FRAC, 150.0, max(0.0, room))
            if stake >= MIN_TRADE_COINS and ask > 0:
                shares = stake / ask
                ledger.buy(mid, car, shares, ask, "calibrated %.3f vs ask %.3f (edge %.3f)" % (cal, ask, buy_edge))
                market_cost += stake
                log("BUY  %-16s %-14s %.1f sh @ %.3f  (model %.3f -> cal %.3f, ask %.3f, edge %+.3f)" %
                    (mid, car, shares, ask, raw, cal, ask, buy_edge))
            continue

        sell_edge = bid - cal
        if held > 0 and sell_edge > EDGE_MARGIN:
            proceeds = held * bid
            if proceeds >= MIN_TRADE_COINS:
                ledger.sell(mid, car, held, bid, "calibrated %.3f vs bid %.3f (edge %.3f)" % (cal, bid, sell_edge))
                log("SELL %-16s %-14s %.1f sh @ %.3f  (model %.3f -> cal %.3f, bid %.3f, edge %+.3f)" %
                    (mid, car, held, bid, raw, cal, bid, sell_edge))


def pole_leader(snap):
    """Whoever currently has the fastest quali time (provisional pole), or None if nobody's set one."""
    q = {k: v for k, v in (snap.get("quali") or {}).items() if v}
    return min(q, key=q.get) if q else None


def pole_endgame(ledger, m, snap):
    """Pole markets only: once <= POLE_ENDGAME_S is left in qualifying, buy a big stake in the current
    provisional leader and stop - one shot, not re-evaluated every tick for the rest of the window."""
    if m["kind"] != "pole" or m["id"] in ledger.endgame_done:
        return
    race = snap.get("race") or {}
    ends, now = race.get("quali_ends_at"), snap.get("now")
    if not ends or not now:
        return
    left = ends - now
    if left <= 0 or left > POLE_ENDGAME_S:
        return
    leader = pole_leader(snap)
    if not leader:
        return
    out = next((o for o in m["outcomes"] if o["car"] == leader and not o["out"]), None)
    if not out or out["ask"] <= 0:
        return
    stake = ledger.cash * POLE_ENDGAME_STAKE_FRAC
    if stake < MIN_TRADE_COINS:
        return
    shares = stake / out["ask"]
    ledger.buy(m["id"], leader, shares, out["ask"],
               "pole endgame: %.0fs left, %s on provisional pole" % (left, leader))
    ledger.endgame_done.add(m["id"])
    log("ENDGAME BUY %-16s %-14s %.1f sh @ %.3f (%.0fs left in quali, leading)" %
        (m["id"], leader, shares, out["ask"], left))


def reconcile_settlements(ledger, data):
    for m in data["settled"]:
        if m["status"] == "void":
            if ledger.void(m["id"]):
                log("VOID   %s" % m["id"])
        elif m.get("winner"):
            if ledger.settle(m["id"], m["winner"]):
                log("SETTLE %s -> %s won" % (m["id"], m["winner"]))


def status_line(ledger, data):
    def price_lookup(mid, car):
        for m in data["markets"] + data["settled"]:
            if m["id"] == mid:
                for o in m["outcomes"]:
                    if o["car"] == car:
                        return o["bid"]
        return None
    unreal = ledger.mark_to_market(price_lookup)
    worth = ledger.cash + unreal
    pnl = worth - ledger.start_cash
    log("wallet: cash=%.1f  in_bets=%.1f  net_worth=%.1f  (%+.1f vs start)  realized_pnl=%+.1f" %
        (ledger.cash, unreal, worth, pnl, ledger.realized_pnl))


async def tick(ledger):
    data = fetch_markets()
    reconcile_settlements(ledger, data)
    snap = state["snap"]
    if snap is None:
        log("waiting for the first live snapshot...")
    else:
        phase = data["phase"]
        for m in data["markets"]:
            if m["status"] != "open":
                continue
            probs = model_probs(m, snap, phase)
            decide_and_trade(ledger, m, probs)
            pole_endgame(ledger, m, snap)
    status_line(ledger, data)
    ledger.save()


async def main(once):
    ledger = Ledger(LEDGER_PATH)
    listener = asyncio.create_task(ws_listener())
    try:
        await asyncio.sleep(2.0)   # give the feed a moment to deliver a first snapshot
        if once:
            await tick(ledger)
            return
        while True:
            try:
                await tick(ledger)
            except Exception as e:
                # a long-running daemon has to outlive a single bad network call - log it and keep
                # going rather than take the whole bot down (this killed it once already: a plain
                # requests.get ReadTimeout on /api/markets was uncaught and ended the process).
                log("tick failed (%s: %s), skipping this round" % (type(e).__name__, e))
            await asyncio.sleep(POLL_S)
    finally:
        listener.cancel()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="one pass, then exit")
    args = ap.parse_args()
    asyncio.run(main(args.once))
