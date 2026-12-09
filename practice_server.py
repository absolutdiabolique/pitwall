"""Local practice mode: you (keyboard) vs your own bot script, head to head, using the real
physics engine (server.py) - no accounts, no live site, just this process.

Run:  python3 practice_server.py [track_type] [bot_path]
      track_type: classic (default) | mixed | power | flowing | street | technical
Then open http://localhost:8731 in a browser.
"""
import json
import math
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(REPO_ROOT)          # so relative bot paths and imports work regardless of launch cwd
sys.path.insert(0, REPO_ROOT)
import server as S
from tests.support.inproc import InProcWorker
from race import setup as SETUP

PORT = 8731
TRACK_TYPE = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] != "classic" else None
BOT_PATH = sys.argv[2] if len(sys.argv) > 2 else "examples/ronchen.py"
TRACK_SEED = 42


class HumanWorker:
    """Stands in for a bot process: controls come from HTTP POSTs instead of drive()."""

    def __init__(self):
        self.lock = threading.Lock()
        self.latest = {"throttle": 0.0, "brake": 0.0, "steer": 0.0, "drs": 0, "pit": False}
        self.error = None
        self.log = []
        self.api = 1

    def ready(self):
        return True

    def check_hang(self):
        pass

    def send(self, world):
        pass

    def stop(self):
        pass

    def set(self, c):
        with self.lock:
            self.latest = {
                "throttle": max(-1.0, min(1.0, float(c.get("throttle", 0.0)))),
                "brake": max(0.0, min(1.0, float(c.get("brake", 0.0)))),
                "steer": max(-1.0, min(1.0, float(c.get("steer", 0.0)))),
                "drs": 100 if c.get("drs") else 0,
                "pit": bool(c.get("pit", False)),
            }


STATE = {"human": None, "bot": None, "lock": threading.Lock()}


def build_world():
    from trackgen.generator import generate
    S.SIM.__init__()
    S.SIM.rules = "practice"
    S.EVENTS.clear()
    S.SIM.cars = {}
    t = generate(TRACK_SEED, TRACK_TYPE) if TRACK_TYPE else S.Track()
    S.set_world(t)

    human = S.Car(1, "you", 1, BOT_PATH, 0, "#00c2ff")
    human.worker = HumanWorker()

    bot = S.Car(2, "bot", 1, BOT_PATH, 1, "#ff2d55")
    bot.worker = InProcWorker(BOT_PATH, S, car_id=bot.id, name=bot.name)
    if bot.api == 2:
        ctx = {"race_id": "practice", "type": TRACK_TYPE or "classic", "laps": 9999, "track": S.GEOM, "budget": 60}
        reply = bot.worker.run_setup(ctx)
        lv = SETUP.NEUTRAL
        if isinstance(reply, dict) and "error" not in reply:
            lv2, err = SETUP.validate(reply)
            if not err:
                lv = lv2
        bot.apply_setup(lv)

    human.box_timer = 0.2
    bot.box_timer = 0.2
    S.SIM.cars = {human.name: human, bot.name: bot}
    return human, bot


STATE["human"], STATE["bot"] = build_world()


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


def car_view(c):
    return {
        "x": c.x, "y": c.y, "h": c.h, "speed": c.speed, "status": c.status,
        "laps": c.laps, "last_lap": c.last_lap, "best_lap": c.best_lap,
        "lap_time": (S.SIM.t - c.lap_start) if c.lap_start is not None else 0.0,
        "damage": c.damage, "wear": getattr(c, "wear", 0.0), "tyre": getattr(c, "compound", "medium"),
        "color": c.color, "grip_now": c.grip(),
    }


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Pitwall Practice</title>
<style>
  html,body{margin:0;background:#0b0d12;color:#e8eaed;font-family:system-ui,sans-serif;height:100%;overflow:hidden}
  #wrap{display:flex;flex-direction:column;height:100%}
  #hud{display:flex;gap:24px;padding:10px 16px;background:#11141b;border-bottom:1px solid #22262f;flex-wrap:wrap}
  .card{min-width:150px}
  .label{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:#8b93a1}
  .big{font-size:22px;font-weight:700}
  .you .big{color:#4fc3ff} .bot .big{color:#ff5a72}
  canvas{position:absolute;inset:0;width:100%;height:100%;display:block;background:#05070a}
  #help{position:absolute;right:18px;bottom:14px;font-size:12px;color:#8b93a1;text-align:right;line-height:1.5}
  #msg{position:absolute;left:18px;bottom:14px;font-size:13px;color:#ffd84d}
</style></head>
<body><div id="wrap">
  <div id="hud">
    <div class="card you"><div class="label">You - speed</div><div class="big" id="y_speed">0 km/h</div></div>
    <div class="card you"><div class="label">You - lap / best</div><div class="big" id="y_lap">0:00.0 / -</div></div>
    <div class="card bot"><div class="label">Bot - speed</div><div class="big" id="b_speed">0 km/h</div></div>
    <div class="card bot"><div class="label">Bot - lap / best</div><div class="big" id="b_lap">0:00.0 / -</div></div>
    <div class="card"><div class="label">Gap (you - bot)</div><div class="big" id="gap">-</div></div>
  </div>
  <div style="position:relative;flex:1">
    <canvas id="c"></canvas>
    <div id="help">&uarr; / W: throttle &nbsp; &darr; / S: brake &nbsp; &larr;&rarr; / A D: steer<br>hold any key for a predicted path &nbsp; Space: pit &nbsp; R: reset</div>
    <div id="msg"></div>
  </div>
</div>
<script>
const cv = document.getElementById('c');
const ctx = cv.getContext('2d');
function resize(){ cv.width = cv.clientWidth; cv.height = cv.clientHeight; }
window.addEventListener('resize', resize);

let track = null;
let params = {wheelbase: 3.6, max_steer: 0.32};
const keys = {};
let pitReq = false;

// camera: follows "you" rather than showing the whole track, zoomed to a radius (metres from
// centre to the near edge of the canvas) that pulls in tighter at low speed and opens up at
// high speed so you can still see what's coming.
const cam = {x: 0, y: 0, radius: 60, inited: false};

function fmt(t){
  if (t==null) return '-';
  const m = Math.floor(t/60), s = t - m*60;
  return (m>0? m+':':'') + s.toFixed(3).padStart(m>0?6:0,'0');
}

async function loadTrack(){
  const r = await fetch('/track'); track = await r.json();
  try { params = await (await fetch('/params')).json(); } catch(e) {}
  resize();
}

function updateCamera(you){
  const targetRadius = Math.max(45, Math.min(160, 45 + you.speed*3.6*0.35));
  if (!cam.inited){ cam.x = you.x; cam.y = you.y; cam.radius = targetRadius; cam.inited = true; }
  const f = 0.12;             // position smoothing
  const fr = 0.04;            // zoom smoothing (slower, so it doesn't pulse)
  cam.x += (you.x - cam.x) * f;
  cam.y += (you.y - cam.y) * f;
  cam.radius += (targetRadius - cam.radius) * fr;
}

function toPx(x,y){
  const s = Math.min(cv.width, cv.height) / (2*cam.radius);
  const px = cv.width/2 + (x - cam.x) * s;
  const py = cv.height/2 - (y - cam.y) * s;
  return [px, py];
}

function drawPoly(pts, color, close){
  ctx.beginPath();
  pts.forEach((p,i)=>{ const [x,y]=toPx(p[0],p[1]); i? ctx.lineTo(x,y) : ctx.moveTo(x,y); });
  if (close) ctx.closePath();
  ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.stroke();
}

function drawCar(c){
  const [x,y] = toPx(c.x, c.y);
  ctx.save(); ctx.translate(x,y); ctx.rotate(-c.h);
  ctx.fillStyle = c.color;
  ctx.beginPath();
  ctx.moveTo(10,0); ctx.lineTo(-7,5); ctx.lineTo(-7,-5); ctx.closePath();
  ctx.fill();
  ctx.restore();
}

function heldSteer(){
  let steer = 0.0;
  if (keys['arrowleft']||keys['a']) steer += 1.0;
  if (keys['arrowright']||keys['d']) steer -= 1.0;
  return steer;
}

function anyDriveKeyHeld(){
  return !!(keys['arrowup']||keys['w']||keys['arrowdown']||keys['s']||keys['arrowleft']||keys['a']||keys['arrowright']||keys['d']);
}

// Bicycle-model dead-reckoning: constant-curvature arc from the car's current pose, assuming
// the held steering (and current speed) stay as they are. Same curvature formula the cars'
// own steering uses (curv = tan(steer*max_steer) / wheelbase) - but capped to what the tyres
// can actually hold at this speed (lat accel = v^2 * curv), or the line shows a geometric
// steering-lock circle the car would really just slide wide of.
function predictPath(x0, y0, h0, speed, steerInput, gripNow){
  const angle = steerInput * params.max_steer;
  let kappa = Math.tan(angle) / params.wheelbase;
  const v = Math.max(speed, 8.0);           // assume at least walking-ish pace so the line isn't tiny when stopped
  if (gripNow){
    const kappaMax = gripNow / (v*v);
    kappa = Math.max(-kappaMax, Math.min(kappaMax, kappa));
  }
  const L = Math.max(18, Math.min(160, v * 2.2));
  const steps = 24, ds = L/steps;
  let x = x0, y = y0, h = h0;
  const pts = [[x,y]];
  for (let i=0;i<steps;i++){
    h += kappa*ds;
    x += Math.cos(h)*ds;
    y += Math.sin(h)*ds;
    pts.push([x,y]);
  }
  return pts;
}

function drawTrajectory(you){
  const pts = predictPath(you.x, you.y, you.h, you.speed, heldSteer(), you.grip_now);
  ctx.beginPath();
  pts.forEach((p,i)=>{ const [x,y]=toPx(p[0],p[1]); i? ctx.lineTo(x,y) : ctx.moveTo(x,y); });
  ctx.setLineDash([6,6]);
  ctx.strokeStyle = 'rgba(79,195,255,0.85)';
  ctx.lineWidth = 2.5;
  ctx.stroke();
  ctx.setLineDash([]);
  const end = pts[pts.length-1];
  const [ex,ey] = toPx(end[0], end[1]);
  ctx.fillStyle = 'rgba(79,195,255,0.85)';
  ctx.beginPath(); ctx.arc(ex,ey,3.5,0,Math.PI*2); ctx.fill();
}

function render(state){
  ctx.clearRect(0,0,cv.width,cv.height);
  if (!track) return;
  if (state) updateCamera(state.you);
  drawPoly(track.left, '#3a4050', true);
  drawPoly(track.right, '#3a4050', true);
  if (track.pit && track.pit.path) drawPoly(track.pit.path, '#5a4a2a', false);
  if (!state) return;
  if (anyDriveKeyHeld()) drawTrajectory(state.you);
  drawCar(state.bot); drawCar(state.you);

  document.getElementById('y_speed').textContent = Math.round(state.you.speed*3.6)+' km/h';
  document.getElementById('b_speed').textContent = Math.round(state.bot.speed*3.6)+' km/h';
  document.getElementById('y_lap').textContent = fmt(state.you.lap_time)+' / '+fmt(state.you.best_lap);
  document.getElementById('b_lap').textContent = fmt(state.bot.lap_time)+' / '+fmt(state.bot.best_lap);
  const d = state.you.laps - state.bot.laps;
  document.getElementById('gap').textContent = d===0 ? 'same lap' : (d>0? ('+'+d+' lap'+(d>1?'s':'')) : (d+' lap'+(d<-1?'s':'')));
}

async function poll(){
  try{
    const r = await fetch('/state');
    const s = await r.json();
    render(s);
  }catch(e){}
  setTimeout(poll, 50);
}

function sendControls(){
  const throttle = (keys['arrowup']||keys['w']) ? 1.0 : 0.0;
  const brake = (keys['arrowdown']||keys['s']) ? 1.0 : 0.0;
  fetch('/controls', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({throttle, brake, steer: heldSteer(), pit: pitReq})});
}

window.addEventListener('keydown', e=>{
  const k = e.key.toLowerCase();
  if (k===' ') { pitReq = !pitReq; document.getElementById('msg').textContent = pitReq? 'Pit requested next time past the entry' : ''; }
  if (k==='r') { fetch('/reset', {method:'POST'}); return; }
  keys[k] = true; sendControls();
});
window.addEventListener('keyup', e=>{ keys[e.key.toLowerCase()] = false; sendControls(); });
window.addEventListener('blur', ()=>{ for (const k in keys) keys[k]=false; sendControls(); });
setInterval(sendControls, 150);

loadTrack().then(()=>poll());
</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/track":
            self._json(S.GEOM)
        elif self.path == "/params":
            self._json({"wheelbase": S.P["wheelbase"], "max_steer": S.P["max_steer"]})
        elif self.path == "/state":
            with S.SIM.lock:
                self._json({"you": car_view(STATE["human"]), "bot": car_view(STATE["bot"]), "t": S.SIM.t})
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {}
        if self.path == "/controls":
            STATE["human"].worker.set(data)
            self._json({"ok": True})
        elif self.path == "/reset":
            with S.SIM.lock:
                STATE["human"], STATE["bot"] = build_world()
            self._json({"ok": True})
        else:
            self.send_response(404)
            self.end_headers()


if __name__ == "__main__":
    print("Pitwall practice mode: http://localhost:%d  (bot: %s, track: %s)" % (
        PORT, BOT_PATH, TRACK_TYPE or "classic"))
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
