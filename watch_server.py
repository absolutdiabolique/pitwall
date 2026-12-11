"""Custom race viewer: watch the real live pitwalls races, or two local bots race each other,
in the same page. No accounts needed for the live side - the race server's read API
(/api/track, /api/snapshot) is public with open CORS, discovered from the live site's own
config.js (window.PITWALL_API). The local side reuses the real physics engine (server.py) with
two bots driven by tests/support/inproc.InProcWorker, same approach as practice_server.py.

This viewer reuses the real site's own frontend (static/js, static/css) unmodified, served
straight off disk, so the broadcast overlay and 3D view are exactly what pitwalls.vercel.app
shows - except the camera is locked to the TV shot (no Director/Chase/Cockpit/Heli/Map picker),
and there's no login/accounts/nav, since this is a read-only community viewer, not the official
client. /api/snapshot for the local side is built with server.py's own live_payload(), the same
function the real race server uses, so the frontend can't tell the difference.

Run:  python3 watch_server.py [track_type] [bot_a] [bot_b]
Then open http://localhost:8732  (add ?mode=local to watch the two local bots instead)
"""
import json
import mimetypes
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(REPO_ROOT)
sys.path.insert(0, REPO_ROOT)
import server as S
from tests.support.inproc import InProcWorker
from race import setup as SETUP

PORT = 8732
LIVE_API = "https://pyzhost.tailca0a48.ts.net"
STATIC_DIR = os.path.join(REPO_ROOT, "static")
OVERRIDE_DIR = os.path.join(REPO_ROOT, "watch_overrides")
VENDOR_DIR = os.path.join(REPO_ROOT, "vendor")
TRACK_TYPE = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] != "classic" else None
BOT_A = sys.argv[2] if len(sys.argv) > 2 else "examples/ronchen.py"
BOT_B = sys.argv[3] if len(sys.argv) > 3 else "examples/v2_template.py"
TRACK_SEED = 42
# local mode has no WebSocket, so the page falls back to polling /api/snapshot; the real site's own
# 300ms interval is tuned for that live WebSocket case, not for polling. The viewer draws cars
# NET_DELAY (200ms) behind the newest snapshot, which is less than 300ms, so for a chunk of every
# cycle there's nothing newer to draw - cars freeze, then leap forward, and the camera lurches after
# them. See the /js/net.js case in do_GET for where this is actually applied (local mode only).
WATCH_POLL_MS = os.environ.get("WATCH_POLL_MS", "50")

MIME_OVERRIDES = {".glb": "model/gltf-binary", ".js": "application/javascript", ".mjs": "application/javascript", ".wasm": "application/wasm"}


def build_local_world():
    from trackgen.generator import generate
    S.SIM.__init__()
    S.SIM.rules = "race"
    S.EVENTS.clear()
    S.SIM.cars = {}
    t = generate(TRACK_SEED, TRACK_TYPE) if TRACK_TYPE else S.Track()
    S.set_world(t)
    cars = []
    for i, (path, owner, color) in enumerate([(BOT_A, "a", "#4fc3ff"), (BOT_B, "b", "#ff5a72")]):
        car = S.Car(i + 1, owner, 1, path, i, color)
        car.worker = InProcWorker(path, S, car_id=car.id, name=car.name)
        if car.api == 2:
            ctx = {"race_id": "watch", "type": TRACK_TYPE or "classic", "laps": 9999, "track": S.GEOM, "budget": 60}
            reply = car.worker.run_setup(ctx)
            lv = SETUP.NEUTRAL
            if isinstance(reply, dict) and "error" not in reply:
                lv2, err = SETUP.validate(reply)
                if not err:
                    lv = lv2
            car.apply_setup(lv)
        car.box_timer = 0.2 + 0.5 * i
        S.SIM.cars[car.name] = car
        cars.append(car)
    return cars


LOCAL_CARS = build_local_world()


def sim_loop():
    dt = 1.0 / S.PHYS_HZ
    next_t = time.perf_counter()
    while True:
        S.SIM.step(dt)
        next_t += dt
        delay = next_t - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
        else:
            next_t = time.perf_counter()


threading.Thread(target=sim_loop, daemon=True).start()


# ---------------------------------------------------------------- page + boot module
# Loads the real site's own CSS/JS (served unmodified from static/) so the broadcast overlay and
# 3D view are pixel-for-pixel what the live site shows. No topbar nav/login/bets - this viewer is
# read-only and doesn't need accounts.
PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>PITWALL Watch · community viewer</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Titillium+Web:ital,wght@0,400;0,600;0,700;0,900;1,900&display=swap" rel="stylesheet">
<link rel="stylesheet" href="/css/tokens.css">
<link rel="stylesheet" href="/css/components.css">
<link rel="stylesheet" href="/css/app.css">
<script type="importmap">
{"imports": {
  "three": "https://unpkg.com/three@0.160.1/build/three.module.js",
  "three/addons/": "https://unpkg.com/three@0.160.1/examples/jsm/"
}}
</script>
</head>
<body>
<div id="stage" hidden></div>
<header class="topbar" id="topbar">
  <a class="wordmark" href="/">PIT<b>WALL</b></a>
  <nav class="topbar__nav" aria-label="Source"><div class="pills">
    <a href="/"%LIVE_CUR%>Live</a><a href="/?mode=local"%LOCAL_CUR%>Local</a>
  </div></nav>
  <div class="topbar__sp"></div>
</header>
<div id="view"></div>
<script>window.PITWALL_API = %API_JS%; window.PITWALL_STREAM = %STREAM_JS%; window.PITWALL_LOWFX = %LOWFX_JS%; window.PITWALL_FANCYLIGHT = %FANCYLIGHT_JS%; window.PITWALL_NOOVERLAY = %NOOVERLAY_JS%; window.PITWALL_MINLIGHT = %MINLIGHT_JS%; window.PITWALL_MEDLIGHT = %MEDLIGHT_JS%; window.PITWALL_POTATO = %POTATO_JS%; window.PITWALL_ULTRA = %ULTRA_JS%; window.PITWALL_PHOTO = %PHOTO_JS%; window.PITWALL_FX = %FX_JS%;</script>
<script type="module" src="/watch.js"></script>
</body>
</html>"""

# The only new code in this viewer: mounts the real broadcast UI, then locks the camera to TV.
WATCH_JS = """
import { on } from "/js/store.js";
import { start } from "/js/net.js";
import { v3ready } from "/js/three/boot.js";
import { mount } from "/js/ui/broadcast_watch.js";

document.body.dataset.route = "live";

await mount(document.getElementById("view"));

// community viewer: TV only - drop the Director/Chase/Cockpit/Heli/Map picker entirely.
const camBar = document.getElementById("cam");
if (camBar) camBar.querySelectorAll("button").forEach((b) => { if (b.dataset.cam && b.dataset.cam !== "tv") b.remove(); });
const v3 = await v3ready();
if (v3) {
  v3.setCam("tv");
  on("cam", (k) => { if (k !== "tv") v3.setCam("tv"); });   // belt and suspenders: drag-to-orbit, keys, anything else
} else {
  const cam = document.getElementById("cam");
  if (cam) cam.innerHTML = "<span style=\\"padding:6px 10px;color:var(--text-2)\\">No WebGL - TV view unavailable</span>";
}
window.addEventListener("keydown", (e) => { if ("1245m".includes(e.key)) e.stopPropagation(); }, true);

const credit = document.querySelector(".bc__credit");
if (credit) credit.insertAdjacentHTML("afterbegin", "community viewer \\u00b7 not the official client<br>");

// stream layout: nothing on screen is clickable, so drop every control - topbar, mode pills, cam bar.
if (window.PITWALL_STREAM) {
  const topbar = document.getElementById("topbar");
  if (topbar) topbar.style.display = "none";
  if (camBar) camBar.style.display = "none";
}

// pure-render mode: a clean still/hero shot with nothing but the 3D view - no HUD at all.
// !important + a CSS rule (not inline styles) because paintCard() does cardEl.style.cssText = ...
// on every repaint, which would otherwise wipe out an inline display:none within one tick.
if (window.PITWALL_NOOVERLAY) {
  const st = document.createElement("style");
  st.textContent = ".bc__tower, .bc__card, .bc__battle, .bc__top, .bc__center, .bc__credit, #topbar, #cam, .bc__scrim { display: none !important; }";
  document.head.appendChild(st);
}

start();
"""


def _serve_from(handler, base_dir, rel_path):
    fp = os.path.normpath(os.path.join(base_dir, rel_path))
    if not (fp == base_dir or fp.startswith(base_dir + os.sep)) or not os.path.isfile(fp):
        handler.send_response(404)
        handler.end_headers()
        return
    ext = os.path.splitext(fp)[1].lower()
    ctype = MIME_OVERRIDES.get(ext) or mimetypes.guess_type(fp)[0] or "application/octet-stream"
    with open(fp, "rb") as f:
        body = f.read()
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            q = parse_qs(urlparse(self.path).query)
            local = q.get("mode", [""])[0] == "local"
            stream = q.get("stream", [""])[0] == "1"
            lowfx = q.get("lowfx", [""])[0] == "1"
            fancylight = q.get("fancylight", [""])[0] == "1"
            nooverlay = q.get("nooverlay", [""])[0] == "1"
            minlight = q.get("minlight", [""])[0] == "1"
            medlight = q.get("medlight", [""])[0] == "1"
            potato = q.get("potato", [""])[0] == "1"
            ultra = q.get("ultra", [""])[0] == "1"
            photo = q.get("photo", [""])[0] == "1"
            # custom rendering amounts: fine-tune (or override entirely, with no tier at all) any
            # single dial a tier would otherwise set - ?px=1.75&shadow=6144&ao=0, etc. Anything not
            # given here falls back to whichever named tier (if any) is active. "hud" is the odd one
            # out: it scales the broadcast HUD overlay (tower/battle/card/cam/banner), not the 3D
            # render, read by watch_overrides/ui/broadcast_watch.js rather than view3d_watch.js.
            fx = {}
            for key in ("px", "shadow", "exposure", "sun", "hemi", "rim", "bloom", "envmap", "hud", "mblur", "grain", "sat", "trees", "grassd"):
                raw = q.get(key, [""])[0]
                if raw != "":
                    try:
                        fx[key] = float(raw)
                    except ValueError:
                        pass
            for key in ("ao", "dof", "smaa", "mb", "grass"):
                raw = q.get(key, [""])[0]
                if raw != "":
                    fx[key] = raw == "1"
            body = (PAGE
                    .replace("%API_JS%", "''" if local else json.dumps(LIVE_API))
                    .replace("%STREAM_JS%", "true" if stream else "false")
                    .replace("%LOWFX_JS%", "true" if lowfx else "false")
                    .replace("%FANCYLIGHT_JS%", "true" if fancylight else "false")
                    .replace("%NOOVERLAY_JS%", "true" if nooverlay else "false")
                    .replace("%MINLIGHT_JS%", "true" if minlight else "false")
                    .replace("%MEDLIGHT_JS%", "true" if medlight else "false")
                    .replace("%POTATO_JS%", "true" if potato else "false")
                    .replace("%ULTRA_JS%", "true" if ultra else "false")
                    .replace("%PHOTO_JS%", "true" if photo else "false")
                    .replace("%FX_JS%", json.dumps(fx))
                    .replace("%LIVE_CUR%", "" if local else ' aria-current="page"')
                    .replace("%LOCAL_CUR%", ' aria-current="page"' if local else "")
                    ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            # net.js is fetched later as a module import, where Referer is the importing script's
            # URL (watch.js), not this page's - a cookie is what actually survives to that request.
            self.send_header("Set-Cookie", f"pitwall_mode={'local' if local else 'live'}; Path=/")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/watch.js":
            body = WATCH_JS.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path in ("/js/three/boot.js", "/js/three/view3d_watch.js", "/js/three/photoreal.js", "/js/ui/broadcast_watch.js"):
            # community-viewer-only overrides (depth-of-field etc.) - never touches static/, so the
            # real site's own three/boot.js and three/view3d.js are untouched and still get served as-is.
            _serve_from(self, OVERRIDE_DIR, path[len("/js/"):])
        elif path == "/js/net.js":
            # net.js is fetched as a module import (by store.js), not from the page's own URL, so
            # it carries no query string of its own, and its Referer is the importing script's URL
            # (watch.js) rather than the page's - the "/" handler above sets a cookie instead, which
            # does survive to this request.
            is_local = "pitwall_mode=local" in self.headers.get("Cookie", "")
            with open(os.path.join(STATIC_DIR, "js", "net.js"), "rb") as f:
                body = f.read()
            if is_local:
                body = body.replace(
                    b"document.hidden || closedForIdle ? 5000 : 300",
                    f"document.hidden || closedForIdle ? 5000 : {WATCH_POLL_MS}".encode(),
                )
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path.startswith("/vendor/"):
            # the car model needs Draco decompression; vendored locally so it never depends on a CDN
            # being reachable (that's what made the car model intermittently fail to load).
            _serve_from(self, VENDOR_DIR, path[len("/vendor/"):])
        elif path.startswith("/css/") or path.startswith("/js/") or path.startswith("/assets/"):
            _serve_from(self, STATIC_DIR, path.lstrip("/"))
        elif path == "/api/track":
            self._json(S.GEOM)
        elif path == "/api/snapshot":
            q = parse_qs(urlparse(self.path).query)
            try:
                since = int(float(q.get("since", ["0"])[0]))
            except ValueError:
                since = 0
            with S.SIM.lock:
                snap, _ = S.live_payload(since if since > 0 else max(0, S.EV_ID[0] - 30))
            self._json(snap)
        else:
            # includes /api/ws: no WebSocket support here, so the client's handshake fails fast
            # and net.js falls back to polling /api/snapshot - no functional difference to it.
            self.send_response(404)
            self.end_headers()


if __name__ == "__main__":
    print("Pitwall watch: http://localhost:%d  (?mode=local for local bots: %s vs %s, track: %s)" % (
        PORT, BOT_A, BOT_B, TRACK_TYPE or "classic"))
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
