"""PITWALL bot (API v2). One script drives both of your cars.

Pure-pursuit racing line + friction-circle braking, plus v2 extras:
- a track-aware setup() that searches the real cost/physics formulas (race/setup.py) against this
  track's actual curvature, instead of guessing from the track name
- ERS that saves its per-lap deploy budget for the single longest straight, since the budget was
  found to bind (verified against the real sim: ~4s/lap spent at the cap under the old uniform
  deploy-on-every-straight rule)
- weather-aware tyre choice and a manual pit-lane drive (v2 has no pit-lane autopilot)
"""
API = 2

import math

# ---- tuning knobs (grid-searched against the real sim: tests/sim/race_tools) ----
GRIP_USE = 0.94       # fraction of the grip limit to drive at
BRAKE_USE = 0.88      # fraction of grip to plan braking with
LINE_GAIN = 400.0     # how hard to cut toward the apex (0 = drive the centerline)
ERS_DEPLOY_SOC = 0.08  # keep a reserve; stop deploying below this charge
DOWNFORCE_FLOOR = 6    # minimum downforce level setup() will consider (see setup())
STRAIGHT_K = 1.0 / 700.0  # |curvature| below this counts as "straight" for ERS/DRS/setup search

# Quali is a lone flying lap (no traffic) and only the grid slot is at stake - form_grid() wipes
# wear/damage before the race either way, and a crash can't retire you outside real "race" rules
# (server.py only checks damage>=1.0 when SIM.rules=="race"), so a spin just costs that one lap,
# not the car. Pushed past the baseline, verified against the real sim (tests/sim/race_tools)
# over many seeds: wide/sweeping corners (power, flowing, mixed - min radius 30m+) take noticeably
# more grip demand with zero wall contact and a clear lap-time gain; tight corners (technical,
# street, classic - min radius <=22m) just slide (kinetic_grip kicks in) without going faster, and
# start clipping the wall past ~0.98 - no upside there, so they stay at the race-safe baseline.
GRIP_USE_QUALI = 1.00
BRAKE_USE_QUALI = 1.00
AGGRESSIVE_QUALI_TYPES = ("power", "flowing", "mixed")

# setup()'s own lap-time estimate is a single flying lap: it has no idea a pit stop costs ~30-35s
# of track time, so it always drives the tyres stat (T) down to free points for the corner/drag
# gains it CAN see, trading real stint length for a fake one-lap edge. Verified against the real
# sim over a full 50-lap race (not just a lap estimate): on technical/street - the tightest, most
# grip-limited types (min radius <=22m) - a harder/more durable tyre buys a real extra stint's
# worth of laps for less than it costs, a net win in every seed tested. On power/flowing/mixed/
# classic the opposite: those points are worth far more spent on drag/downforce (long straights,
# wide corners), so pushing T there was a net loss (~15-45s) in every seed tested despite
# sometimes still saving a stop.
TIGHT_TYPES = ("technical", "street")

P = {}
LONGEST = (0.0, 0.0, 0.0)   # (start_s, end_s, length_m) of this track's longest straight
TRACK_LEN = 0.0
TRACK_TYPE = "classic"
SETUP_K_DOWN = None    # absolute k_down/k_drag/mass for whatever setup() actually picked;
SETUP_K_DRAG = None    # None until setup() runs once, so corner_speed() falls back to the
SETUP_MASS = None      # base physics constants (the neutral car) until then.


def init(track, params):
    global LONGEST, TRACK_LEN, TRACK_TYPE
    P.update(params)
    k = track.get("curvature") or []
    s = track.get("s") or []
    length = track.get("length") or 0.0
    TRACK_LEN = length
    TRACK_TYPE = track.get("type", "classic")
    LONGEST = _find_longest_straight(k, s, length)


def _find_longest_straight(k, s, length):
    n = len(k)
    if n < 3 or length <= 0:
        return (0.0, 0.0, 0.0)
    flags = [abs(v) < STRAIGHT_K for v in k]
    if all(flags):
        return (0.0, length, length)
    if not any(flags):
        return (0.0, 0.0, 0.0)
    rot = flags.index(False)              # break the circular run at a non-straight point
    f = flags[rot:] + flags[:rot]
    best_len, best_start, i = 0, 0, 0
    while i < n:
        if f[i]:
            j = i
            while j < n and f[j]:
                j += 1
            if j - i > best_len:
                best_len, best_start = j - i, i
            i = j
        else:
            i += 1
    start_idx = (rot + best_start) % n
    end_idx = (rot + best_start + best_len) % n
    start_s = s[start_idx]
    end_s = s[end_idx] if end_idx != 0 else length
    return (start_s, end_s, best_len * (length / n))


def _on_longest_straight(s_pos):
    start, end, L = LONGEST
    if L <= 0:
        return False
    if start <= end:
        return start <= s_pos <= end
    return s_pos >= start or s_pos <= end          # the straight wraps past the start/finish line


# ---------------- track-aware setup() ----------------
STATS = ("downforce", "drag", "battery", "tyres", "weight")


def _stat_cost(levels):
    return sum(l * l / 4.0 + l for l in levels)


def _effects(D, R, B, W, base_k_down, base_k_drag):
    """-> (k_down, k_drag, mass): ABSOLUTE coefficients (not the 0..~1.1 multiplier race/setup.py
    calls "k_down"/"k_drag") - the server always uses P['k_down']*multiplier, P['k_drag']*multiplier
    (server.py Car.apply_setup / grip() / drag), so the search must too or every corner limit comes
    out identical regardless of downforce level (that was the bug the first version of this had:
    it compared the dimensionless multiplier directly against curvature, so denominators never
    went negative and the 120 m/s "straight" cap always won)."""
    battery_mj = 2.0 + 0.3 * B
    k_down_mult = 0.94 + 0.012 * D
    k_drag_mult = (1.06 - 0.012 * R) * (1 + 0.010 * (D - 5))
    mass = 800.0 + 6.0 * (battery_mj - 2.0) + 12.0 - 2.4 * W
    # the server also scales both aero coefficients by BASE_MASS/mass (server.py Car.apply_setup),
    # so a heavier car loses some of its downforce/drag along with the F=ma penalty
    k_down = base_k_down * k_down_mult * (800.0 / mass)
    k_drag = base_k_drag * k_drag_mult * (800.0 / mass)
    return k_down, k_drag, mass


def _estimate_lap(ks, ds, D, R, B, W, mu_base, g, power, max_drive_accel, base_k_down, base_k_drag):
    """Same shape as trackgen.generator.lap_model: backward braking pass, forward power-limited
    pass, but using THIS bot's own GRIP_USE/BRAKE_USE and the real per-setup k_down/k_drag/mass,
    so the search optimizes for how this bot actually drives, not a generic point-mass model."""
    k_down, k_drag, mass = _effects(D, R, B, W, base_k_down, base_k_drag)
    n = len(ks)
    mu = mu_base * GRIP_USE
    vmax = []
    for kk in ks:
        den = abs(kk) - mu * k_down
        vmax.append(120.0 if den <= 1e-6 else min(120.0, math.sqrt(mu * g / den)))
    for _ in range(2):
        for i in range(n - 1, -1, -1):
            vn = vmax[(i + 1) % n]
            g_av = mu * BRAKE_USE * (g + k_down * vn * vn)
            lat = vn * vn * abs(ks[(i + 1) % n])
            a_b = math.sqrt(max(g_av * g_av - lat * lat, 0.15 * g_av * g_av)) + k_drag * vn * vn
            vmax[i] = min(vmax[i], math.sqrt(vn * vn + 2 * a_b * ds))
    for _ in range(2):
        for i in range(n):
            vp = vmax[i - 1]
            acc = min(power / mass / max(vp, 1.0), max_drive_accel) - k_drag * vp * vp
            vmax[i] = min(vmax[i], math.sqrt(max(vp * vp + 2 * max(acc, 0.0) * ds, 1.0)))
    return sum(ds / max(v, 1.0) for v in vmax)


def setup(ctx):
    global SETUP_K_DOWN, SETUP_K_DRAG, SETUP_MASS
    track = ctx.get("track") or {}
    ks_full = track.get("curvature")
    length = track.get("length")
    base_k_down = P.get("k_down", 0.00265)
    base_k_drag = P.get("k_drag", 0.00098)
    if not ks_full or not length:
        levels = {"downforce": 6, "drag": 4, "battery": 5, "tyres": 5, "weight": 3}
    else:
        step = max(1, len(ks_full) // 150)
        ks = ks_full[::step]
        ds = length / len(ks)
        mu_base = P.get("mu", 1.75)
        g = P.get("g", 9.81)
        power = P.get("power", 760000.0)
        max_drive_accel = P.get("max_drive_accel", 13.0)

        best = None
        # a pure-speed optimum will happily go to D=0: fastest solo, but verified (tests/sim) to
        # cause heavy contact in real traffic - no grip margin left for an evasive line. Keep a
        # floor so the car still has something in reserve when it isn't alone on track.
        t_candidates = (10,) if TRACK_TYPE in TIGHT_TYPES else (3, 5)
        for D in range(DOWNFORCE_FLOOR, 11):
            for R in range(0, 11):
                for B in (3, 5):
                    for T in t_candidates:
                        fixed_cost = (D * D / 4.0 + D) + (R * R / 4.0 + R) + (B * B / 4.0 + B) + (T * T / 4.0 + T)
                        remaining = 60.0 - fixed_cost
                        if remaining < 0:
                            continue
                        W = 0                   # weight only ever helps pace: spend whatever's left on it
                        for w in range(10, -1, -1):
                            if w * w / 4.0 + w <= remaining + 1e-9:
                                W = w
                                break
                        lap = _estimate_lap(ks, ds, D, R, B, W, mu_base, g, power, max_drive_accel,
                                             base_k_down, base_k_drag)
                        if best is None or lap < best[0]:
                            best = (lap, {"downforce": D, "drag": R, "battery": B, "tyres": T, "weight": W})
        levels = best[1] if best else {"downforce": 6, "drag": 4, "battery": 5, "tyres": 5, "weight": 3}
    assert _stat_cost(levels.values()) <= 60.0 + 1e-6
    # cache the ABSOLUTE k_down/k_drag/mass this setup actually produces, so drive()'s corner-speed
    # and braking-distance math uses the real cornering grip instead of assuming the neutral car
    SETUP_K_DOWN, SETUP_K_DRAG, SETUP_MASS = _effects(
        levels["downforce"], levels["drag"], levels["battery"], levels["weight"], base_k_down, base_k_drag)
    return levels


def corner_speed(k, grip_factor, grip_use=GRIP_USE):
    mu = P["mu"] * grip_factor * grip_use
    k_down = SETUP_K_DOWN if SETUP_K_DOWN is not None else P["k_down"]
    den = abs(k) - mu * k_down
    if den <= 1e-6:
        return 120.0
    return min(120.0, math.sqrt(mu * P["g"] / den))


SPRINT_LAPS = 4   # laps-to-go at/below which durability stops mattering - see pick_tyre()


def pick_tyre(weather, in_quali=False, laps_left=None):
    # Crossovers per race/weather.py's own grip table: slicks -> inters ~0.22, inters -> wets
    # ~0.78 (confirmed against GRIP there: at w=0.4 inter grip 0.82 clearly beats wet's 0.75,
    # so switching to wet much earlier than that - which this used to do - throws away grip).
    wetness = (weather or {}).get("wetness", 0.0)
    if wetness > 0.78:
        return "wet"
    if wetness > 0.22:
        return "inter"
    if in_quali:
        # form_grid() zeroes wear/damage for everyone before the race, so whatever the tyres
        # look like at the end of quali is thrown away - softest dry compound is free grip.
        return "soft"
    # Dry compound by track type: tested soft/medium/hard over full races on every generated
    # type, both solo and in 5-car traffic (tests/sim). Hard wins almost everywhere on pure
    # race time - fewer pit stops outweighs its small grip deficit - but two types override
    # that: "technical" (the most corner-dominated type) is grip-limited enough all lap that
    # medium's extra grip earns back more than hard saves in stops; "power" stays medium for a
    # different reason - hard's grip deficit was confirmed (in isolation) to cost real traffic
    # safety margin there specifically (a collision + meaningful damage that medium didn't have),
    # so the ~1 s/lap it costs is kept rather than traded for that risk.
    normal = "medium" if TRACK_TYPE in ("technical", "power") else "hard"
    # A tyre fitted at the pit stop only has to last to the chequered flag, not survive a full
    # stint - with laps_left this short, durability can't possibly earn back its grip deficit
    # before the race ends, so fit the faster compound instead (dry-compound tier only - this
    # never touches the wet-weather branches above). Verified against the real sim: a no-op
    # whenever the final stint isn't actually short (same stop count, identical time), and a
    # real, safe gain (+1.5-2.1s, no extra stop, no damage) when it is.
    if laps_left is not None and laps_left <= SPRINT_LAPS:
        return {"hard": "medium", "medium": "soft", "soft": "soft"}[normal]
    return normal


def _tyre_wrong_for_conditions(current_tyre, weather):
    # Hysteresis margin around the same crossovers so a borderline wetness doesn't flip-flop
    # the tyre choice (and trigger a pit) every few ticks.
    wetness = (weather or {}).get("wetness", 0.0)
    if current_tyre not in ("inter", "wet"):
        return wetness > 0.27
    if current_tyre == "inter":
        return wetness < 0.17 or wetness > 0.83
    return wetness < 0.73    # current_tyre == "wet"


def drive_pit_lane(me):
    # pit_out: just get up to the lane limit (or past it, once clear of the limiter zone).
    # pit_in: brake for the limiter line, then for the box mark - box_u is BEHIND you once
    # you've left it, so it must never be consulted during pit_out (that was the bug: reusing
    # a single "distance to box" braking target in both directions left the car re-triggering
    # its own "stopped at the box" brake the instant it started pulling away).
    pit = me.get("pit") or {}
    state = pit.get("state")
    u = pit.get("u", 0.0)
    box_u = pit.get("box_u", u)
    limit_from_u = pit.get("limit_from_u", 0.0)
    limit_to_u = pit.get("limit_to_u", 0.0)
    speed = pit.get("speed", me.get("speed", 0.0))
    speed_limit = pit.get("speed_limit", 80 / 3.6)
    # v2 pit lanes have no auto-limiter - a 0.3 m/s overspeed is a flat +15s, so this margin
    # is deliberately generous: a few tenths of a second of lost pit-lane time is far cheaper
    # than one speeding penalty, let alone the "over by 10 km/h" +25s tier on top of it.
    lim = speed_limit - 2.2

    if state == "pit_out":
        vt = lim if u < limit_to_u else 60.0
    else:  # pit_in
        togo = box_u - u
        line = limit_from_u - u
        # brake as if grip only gives 10 m/s^2 (real figure is higher) so a worse-than-expected
        # surface still has the car under `lim`, not just barely at it, when it crosses the line.
        vt = min(math.sqrt(max(0.0, lim * lim + 2 * 10.0 * max(line - 0.12 * speed, 0.0))), 60.0)
        vt = min(vt, math.sqrt(max(0.0, 2 * 7.0 * max(togo - 0.15, 0.0))))
        if togo < 0.3 and speed < 0.6:
            vt = 0.0

    if speed < vt - 0.3:
        throttle, brake = 1.0, 0.0
    elif speed > vt + 0.2:
        throttle, brake = 0.0, min(1.0, (speed - vt) / 1.5 + 0.4)
    else:
        throttle, brake = 0.15, 0.0
    if vt == 0.0:
        throttle, brake = 0.0, 1.0

    return {"throttle": throttle, "brake": brake, "steer": 0.0}


def drive(state):
    me = state["me"]
    ahead = state["ahead"]
    weather = state.get("weather")
    v = me["speed"]
    in_quali = (state.get("session") or {}).get("type") == "quali"
    quali_push = in_quali and TRACK_TYPE in AGGRESSIVE_QUALI_TYPES
    grip_use = GRIP_USE_QUALI if quali_push else GRIP_USE
    brake_use = BRAKE_USE_QUALI if quali_push else BRAKE_USE

    session = state.get("session") or {}
    laps_total = session.get("laps_total")
    laps_left = (laps_total - me.get("laps", 0)) if laps_total is not None else None
    tyre = pick_tyre(weather, in_quali, laps_left)

    if me.get("in_pit") or me.get("status") in ("pit_in", "boxed", "pit_out"):
        out = drive_pit_lane(me)
        out.update({
            "drs": 0, "ers": 0.0, "pit": False, "tyre": tyre,
            "service": {"tyres": 4, "compound": tyre, "repair": me.get("damage", 0.0) > 0.08},
            # "auto" asks the server to hold the release until the lane is clear instead of
            # forcing it - forcing it ("release": True) risks a flat +10s unsafe-release penalty
            # whenever another car happens to be passing the box, for no time gained since the
            # server releases "auto" the instant it's actually safe anyway.
            "release": "auto",
        })
        return out

    surf = P["surface"].get(me["surface"], 1.0)
    gf = me["tyre_grip_factor"] * (1 - 0.3 * me["damage"]) * (surf if surf < 0.9 else 1.0)

    # ---------- target speed: corner limits, then a backward braking pass ----------
    mu = P["mu"] * gf
    k_down = SETUP_K_DOWN if SETUP_K_DOWN is not None else P["k_down"]
    k_drag = SETUP_K_DRAG if SETUP_K_DRAG is not None else P["k_drag"]
    vmax = [corner_speed(p["curvature"], gf, grip_use) for p in ahead]
    for i in range(len(ahead) - 2, -1, -1):
        vn = vmax[i + 1]
        g_av = mu * brake_use * (P["g"] + k_down * vn * vn)
        lat = vn * vn * abs(ahead[i + 1]["curvature"])
        a_b = math.sqrt(max(g_av * g_av - lat * lat, 0.15 * g_av * g_av)) + k_drag * vn * vn
        vmax[i] = min(vmax[i], math.sqrt(vn * vn + 2 * a_b * (ahead[i + 1]["d"] - ahead[i]["d"])))
    lead = min(1.0, v * 0.12 / 10.0)
    target = vmax[0] + (vmax[1] - vmax[0]) * lead

    # ---------- racing line + traffic ----------
    look = max(12.0, min(48.0, 9.0 + 0.36 * v))
    i = min(len(ahead) - 2, int(look // 10))
    u = (look - ahead[i]["d"]) / 10.0
    pa, pb = ahead[i], ahead[i + 1]
    tx = pa["x"] + (pb["x"] - pa["x"]) * u
    ty = pa["y"] + (pb["y"] - pa["y"]) * u
    th = pa["heading"]
    k_here = max((p["curvature"] for p in ahead[i:i + 4]), key=abs)
    offset = max(-5.0, min(5.0, k_here * LINE_GAIN))

    for o in state["cars"]:
        if o["in_pit"] or o["ghost"]:
            continue
        if 0 < o["rel_x"] < 40 and abs(o["rel_y"]) < 4.0:
            closing = v - o["speed"]
            if closing > -1:
                side = 1 if o["lateral_offset"] < 0 else -1
                offset = max(-5.5, min(5.5, o["lateral_offset"] + side * 4.2))
            if o["rel_x"] < 14 and abs(o["rel_y"]) < 2.4:
                target = min(target, o["speed"] - 1.0)

    tx += -math.sin(th) * offset
    ty += math.cos(th) * offset

    # ---------- pure pursuit steering ----------
    c, s = math.cos(me["heading"]), math.sin(me["heading"])
    dx, dy = tx - me["x"], ty - me["y"]
    fx = dx * c + dy * s
    fy = -dx * s + dy * c
    curv = 2 * fy / max(1.0, fx * fx + fy * fy)
    steer = math.atan(curv * P["wheelbase"]) / P["max_steer"]

    if abs(me["heading_error"]) > 1.3:
        target = min(target, 10.0)

    # ---------- pedals ----------
    if v < target - 0.8:
        throttle, brake = 1.0, 0.0
    elif v > target + 0.3:
        throttle, brake = 0.0, min(1.0, (v - target) / 2.0)
    else:
        throttle, brake = 0.5, 0.0
    grip = me["grip_now"]
    lat_need = v * v * abs(ahead[1]["curvature"])
    brake_cap = math.sqrt(max(0.0, grip * grip - lat_need * lat_need)) / (P["brake_limit"] * grip + 1e-6)
    # was max(0.15, brake_cap * 0.95): a floor that FORCED at least 15% brake even when brake_cap says
    # there's truly zero spare grip left after cornering. At a tight apex that 15% comes straight out of
    # the lateral budget, pushing the car past the friction circle into a slide right when margin is
    # thinnest - confirmed against real replay telemetry (Ridgeway) that this is exactly where the car
    # loses big chunks of time. brake_cap itself is already the correct ceiling; let it reach zero.
    brake = min(brake, brake_cap * 0.95)
    if me["sliding"]:
        steer += 0.08 * me["v_lat"]
        throttle, brake = min(throttle, 0.2), min(brake, 0.3)

    # ---------- DRS ----------
    # Legality (the real zone mask, plus a 1 s gap to the car ahead in races) is fully server-
    # gated regardless of what's requested - but requesting it everywhere off the brakes was
    # tested and actually cost safety in races (2 collisions where there'd been 0 on the fastest
    # track type): being faster meant catching backmarkers sooner, with less downforce margin to
    # react. Quali has NO gap rule and is a clean solo lap, so there the server gate alone is
    # enough and the geometric pre-check only costs free pace; keep the conservative check for
    # races, where it's actually earning its keep.
    horizon = max(60.0, v * 1.2)
    straight = all(abs(p["curvature"]) < 1 / 600 for p in ahead if p["d"] <= horizon)
    drs = 100 if brake == 0 and (in_quali or straight) else 0

    # ---------- ERS: harvest under braking; deploy, but save the per-lap budget for the
    # longest straight (that's where the extra 150 kW is worth the most time) ----------
    ers_state = me.get("ers") or {}
    soc = ers_state.get("soc", 0.0)
    deploy_left = ers_state.get("deploy_left_mj", 4.0)
    on_big_straight = _on_longest_straight(me.get("s", 0.0))
    big_straight_reserve_mj = 0.15 * (LONGEST[2] / 80.0) if LONGEST[2] > 0 else 0.0
    if brake > 0.05:
        ers = -1.0
    elif throttle > 0.3 and soc > ERS_DEPLOY_SOC and deploy_left > 0.05:
        if on_big_straight or not straight:
            ers = 1.0 if straight else 0.5
        elif deploy_left > big_straight_reserve_mj + 0.3:
            ers = 1.0      # plenty of budget left over even after reserving for the big straight
        else:
            ers = 0.0       # save it
    else:
        ers = 0.0

    # ---------- strategy ----------
    # PIT_WEAR isn't actually track-type-neutral - confirmed against the real sim (15-lap and full
    # 50-lap races, 5 generated tracks): on power/flowing/mixed, pitting earlier (~0.65) matched or
    # beat 0.72 with less/no damage; on technical/street (already running the durable T=10 tyre from
    # setup()), 0.72 picked up real damage that a LATER stop (~0.82) avoided instead. Same TIGHT_TYPES
    # split setup() already uses for the tyres stat - saved ~12s over a full race in testing.
    pit_wear = 0.82 if TRACK_TYPE in TIGHT_TYPES else 0.65
    pit = (me["tyre_wear"] > pit_wear or me["damage"] > 0.45
           or _tyre_wrong_for_conditions(me["tyre"], weather))

    return {
        "throttle": throttle, "brake": brake, "steer": max(-1, min(1, steer)),
        "drs": drs, "ers": ers, "pit": pit, "tyre": tyre,
    }
