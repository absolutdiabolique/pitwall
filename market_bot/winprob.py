"""Python replica of PITWALL's client-side win-probability model (js/winprob.js / markets/winprob.py).
Same features, same weights (winprob_model.json) -> same price the site itself trades at.
"""
import json
import math
import os

MODEL_PATH = os.path.join(os.path.dirname(__file__), "winprob_model.json")
with open(MODEL_PATH) as f:
    MODELS = json.load(f)

# Self-reported (pred, actual) calibration points for the deployed models, lifted straight from the
# training report embedded in /models/winprob.json (the site's own cross-validated accuracy by
# predicted-probability bin, ~27-29 historical races). The deployed model is NOT corrected by this at
# inference time (predict() below matches the site's own uncorrected output exactly - verified against
# a live snapshot), so this is the one concrete, publicly-documented edge available: the "race" model is
# measurably overconfident on favourites (it said ~80%/~96% in the top two bins; they actually won
# ~65%/~83% of the time), and "pole" leans the other way in its mid bins. calibrate() remaps a raw
# probability through this curve as a secondary, better-calibrated estimate to trade against.
CALIBRATION = {
    "race": [
        (0.002980, 0.005577), (0.033434, 0.039201), (0.073890, 0.081803), (0.136729, 0.127762),
        (0.259641, 0.218512), (0.413377, 0.366937), (0.590386, 0.622979), (0.799233, 0.652168),
        (0.957338, 0.825513), (1.0, 0.95),
    ],
    "pole": [
        (0.005970, 0.0), (0.034101, 0.023071), (0.073491, 0.092807), (0.147091, 0.129464),
        (0.248914, 0.181317), (0.423517, 0.540383), (0.603847, 0.749130), (0.769498, 0.796804),
        (1.0, 0.9),
    ],
}


def calibrate(kind, p):
    """Map a raw model probability through its published calibration curve (monotonic piecewise-linear,
    clamped at the ends). Independent per-outcome, so a market's calibrated probabilities no longer sum
    to exactly 1 - that's expected, it's a per-outcome fair-value correction, not a new joint model."""
    pts = CALIBRATION.get(kind)
    if not pts or p <= pts[0][0]:
        return pts[0][1] if pts else p
    if p >= pts[-1][0]:
        return pts[-1][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= p <= x1:
            t = (p - x0) / (x1 - x0) if x1 > x0 else 0.0
            return y0 + t * (y1 - y0)
    return p

TYPES = ["classic", "power", "technical", "street", "flowing", "mixed"]
TYRES = ["soft", "medium", "hard", "inter", "wet"]
PIT = {"pit_in", "boxed", "pit_out"}


def num(v, d=0.0):
    if v is None or v == "":
        return d
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    try:
        x = float(v)
    except (TypeError, ValueError):
        return d
    return x if math.isfinite(x) else d


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def team(name):
    return str(name).split("#")[0]


def median(xs):
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return None
    return xs[(n - 1) // 2] if n % 2 else 0.5 * (xs[n // 2 - 1] + xs[n // 2])


def team_quali(snap):
    out = {}
    for name, t0 in (snap.get("quali") or {}).items():
        t = num(t0, None)
        if t is None or t <= 0:
            continue
        k = team(name)
        out[k] = min(t, out.get(k, 1e9))
    return out


def form(snap, c):
    r = (snap.get("ratings") or {}).get(str(c.get("owner") or team(c.get("name", ""))))
    return num(r, 0.5)


def context(snap):
    wx = snap.get("weather") or {}
    race = snap.get("race") or {}
    typ = race.get("type") or "classic"
    return {"rain": num(wx.get("rain")), "wet": num(wx.get("wetness")), "type": typ if typ in TYPES else "mixed"}


def pre_race_snap(entries, snap, L):
    tq = team_quali(snap)
    rat = snap.get("ratings") or {}

    def key(e):
        t = tq.get(e["owner"])
        name = str(e["name"])
        n = int(name.split("#")[-1]) if "#" in name else 1
        return (0 if t else 1, t or 0, -num(rat.get(e["owner"]), 0.5), e["owner"], n)

    grid = sorted(entries, key=key)
    cars = []
    for i, e in enumerate(grid):
        cars.append({
            "name": e["name"], "owner": e["owner"], "laps": 0, "s": -(14.0 + 9.0 * i), "st": "track",
            "tyre": "medium", "wear": 0, "dmg": 0, "age": 0, "stops": 0, "pen": 0,
            "bat": 1.0 if e.get("api") == 2 else None, "last": None, "best": None,
        })
    out = dict(snap)
    out["cars"] = cars
    return out


def race_features(snap, L):
    L = float(L)
    race = snap.get("race") or {}
    total = max(1, int(num(race.get("laps_total"), 50)))
    cars = [c for c in (snap.get("cars") or []) if c.get("st") != "retired"]
    if not cars:
        return [], []
    prog = {c["name"]: num(c.get("laps")) * L + num(c.get("s")) for c in cars}
    on_track = [prog[c["name"]] for c in cars if c.get("st") not in PIT]
    if on_track:
        last = min(on_track)
        for c in cars:
            if c.get("st") in PIT and num(c.get("laps")) == 0:
                prog[c["name"]] = min(prog[c["name"]], last - 1.0)
    lead = max(prog.values())
    left = max(0.0, total * L - lead) / L
    order = sorted(range(len(cars)), key=lambda i: (-prog[cars[i]["name"]], i))
    order_cars = [cars[i] for i in order]
    rank = {c["name"]: i for i, c in enumerate(order_cars)}
    bests = [num(c.get("best"), None) for c in cars]
    bests = [b for b in bests if b]
    lasts = [num(c.get("last"), None) for c in cars]
    lasts = [b for b in lasts if b]
    mb, ml = median(bests), median(lasts)
    tq = team_quali(snap)
    tqv = list(tq.values())
    pole = min(tqv) if tqv else None
    ctx = context(snap)
    n = len(cars)
    names, rows = [], []
    feat_order = MODELS["race"]["features"]
    for c in cars:
        nm = c["name"]
        i = rank[nm]
        gap = (lead - prog[nm]) / L
        ahead = prog[order_cars[i - 1]["name"]] - prog[nm] if i > 0 else 0.0
        behind = prog[nm] - prog[order_cars[i + 1]["name"]] if i + 1 < n else 0.0
        best, last = num(c.get("best"), None), num(c.get("last"), None)
        q = tq.get(str(c.get("owner") or team(nm)))
        bat = c.get("bat")
        f = {
            "gap_laps": min(gap, 5), "gap_per_lap_left": min(gap / (left + 0.5), 5),
            "rank_frac": i / max(1, n - 1), "is_leader": 1 if i == 0 else 0,
            "ahead_m": min(ahead, 2000) / 1000, "behind_m": min(behind, 2000) / 1000,
            "laps_left_frac": left / total, "laps_left_log": math.log1p(left),
            "s_frac": (num(c.get("s")) % L) / L,
            "pace_best": clamp((best - mb) / mb, -0.2, 0.2) if best and mb else 0,
            "pace_last": clamp((last - ml) / ml, -0.2, 0.5) if last and ml else 0,
            "has_best": 1 if best else 0,
            "quali_gap": clamp((q - pole) / pole, 0, 0.2) if q and pole else 0,
            "has_quali": 1 if q else 0,
            "wear": num(c.get("wear")), "dmg": num(c.get("dmg")),
            "age": min(num(c.get("age")), 60) / 10, "stops": min(num(c.get("stops")), 6),
            "pitreq": 1 if c.get("pitreq") else 0, "pen": min(num(c.get("pen")), 60) / 10,
            "in_pit": 1 if c.get("st") in PIT else 0,
            "api2": 0 if bat is None else 1, "bat": num(bat),
            "rain": ctx["rain"], "wet": ctx["wet"], "n_cars": n / 20, "form": form(snap, c),
        }
        for t in TYRES:
            f["tyre_" + t] = 1 if c.get("tyre") == t else 0
        for t in TYPES:
            f["type_" + t] = 1 if ctx["type"] == t else 0
        names.append(nm)
        rows.append([f[k] for k in feat_order])
    return names, rows


def pole_features(snap):
    cars = [c for c in (snap.get("cars") or [])
            if int(num(c.get("num"), 1)) == 1 or str(c.get("name", "")).endswith("#1")]
    if not cars:
        return [], []
    q = {k: num(v, None) for k, v in (snap.get("quali") or {}).items()}
    times = {c["name"]: q.get(c["name"]) for c in cars}
    valid = sorted(t for t in times.values() if t)
    pole = valid[0] if valid else None
    bests = [num(c.get("best"), None) for c in cars]
    bests = [b for b in bests if b]
    mb = min(bests) if bests else None
    race = snap.get("race") or {}
    ends, now = num(race.get("quali_ends_at"), None), num(snap.get("now"), None)
    tl = clamp((ends - now) / 900, 0, 1) if ends and now else 1
    ctx = context(snap)
    n = len(cars)
    feat_order = MODELS["pole"]["features"]
    names, rows = [], []
    for c in cars:
        t = times.get(c["name"])
        b = num(c.get("best"), None)
        f = {
            "q_gap": clamp((t - pole) / pole, 0, 0.2) if t and pole else 0.2,
            "q_has_time": 1 if t else 0,
            "q_rank_frac": valid.index(t) / max(1, n - 1) if t else 1,
            "q_best_gap": clamp((b - mb) / mb, 0, 0.2) if b and mb else 0.2,
            "q_has_best": 1 if b else 0, "q_time_left": tl,
            "q_on_track": 1 if c.get("st") == "track" else 0,
            "api2": 0 if c.get("bat") is None else 1,
            "rain": ctx["rain"], "wet": ctx["wet"], "n_cars": n / 20, "form": form(snap, c),
        }
        for t2 in TYPES:
            f["type_" + t2] = 1 if ctx["type"] == t2 else 0
        names.append(c["name"])
        rows.append([f[k] for k in feat_order])
    return names, rows


def scores(model, rows, temperature=1.0):
    mu, sd, layers = model["mu"], model["sd"], model["layers"]
    out = []
    for r in rows:
        h = [(x - mu[i]) / sd[i] for i, x in enumerate(r)]
        for li, (W, b) in enumerate(layers):
            nh = []
            for j, row in enumerate(W):
                s = sum(row[k] * h[k] for k in range(len(row))) + b[j]
                nh.append(s)
            if li < len(layers) - 1:
                nh = [math.tanh(x) for x in nh]
            h = nh
        out.append(h[0] / temperature)
    return out


def softmax(zs):
    if not zs:
        return []
    m = max(zs)
    e = [math.exp(z - m) for z in zs]
    tot = sum(e)
    return [v / tot for v in e]


def predict(kind, snap, L=None, temperature=1.0):
    model = MODELS.get(kind)
    names, rows = race_features(snap, L) if kind == "race" else pole_features(snap)
    if not names:
        return {}
    if not model:
        return {n: 1.0 / len(names) for n in names}
    p = softmax(scores(model, rows, temperature))
    return {n: p[i] for i, n in enumerate(names)}


def market_probs(kind, phase, snap, entries, ratings, L, temperature=1.0):
    snap = dict(snap, ratings=ratings or {})
    if kind == "race":
        if phase == "race":
            return predict("race", snap, L, temperature)
        q = snap.get("quali") if phase in ("quali", "grid") else {}
        return predict("race", pre_race_snap(entries, dict(snap, quali=q or {}), L), L, temperature)
    if phase == "quali":
        return predict("pole", snap, L, temperature)
    cars = [{"name": e["name"], "owner": e["owner"], "num": 1, "st": "boxed", "best": None,
             "bat": 1.0 if e.get("api") == 2 else None} for e in entries]
    race = dict(snap.get("race") or {}, quali_ends_at=None)
    return predict("pole", dict(snap, cars=cars, quali={}, race=race), L, temperature)
