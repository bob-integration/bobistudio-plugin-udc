# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

# ─────────────────────────────────────────────────────────────────────────────
# UDC plugin — Up/Down/Cross converter GÉOMÉTRIQUE. Adapte n'importe quelle entrée
# vidéo du pipeline MXL vers un format de SORTIE cible : résolution (up/down),
# frame rate (cross) et chroma (4:2:0/4:2:2/4:4:4). Moteur numpy pur (pas de ffmpeg) :
# rééchantillonnage bilinéaire des plans Y/U/V + conversion de cadence sample-and-hold.
#   Entrée : input_shm (câblable à chaud) ; le format d'entrée est INJECTÉ au câblage
#            (input_format), avec repli auto-détection depuis la taille du shm.
#   Sortie : {hostname}_udc ; format réglable À CHAUD via :8082/params.
#   La CONVERSION D'ESPACE COLORIMÉTRIQUE (709/2020/HDR) est HORS périmètre : c'est
#   un plugin séparé (l'UDC ne fait que du géométrique). Voir les idées produit.
#
# Template str.format : SEULS {config} / {hostname} / {plugin_version} sont des
# placeholders. TOUTE autre accolade littérale doit être doublée {{ }}.
# ─────────────────────────────────────────────────────────────────────────────
import mmap, struct, time, threading, json, os, signal, math
from collections import deque
from http.server import HTTPServer, BaseHTTPRequestHandler
import numpy as np
import bobimxl   # migration MXL Phase 1 : entrée via Reader, sortie via Writer

class RollingMs:
    def __init__(self, n=30):
        self.d = deque(maxlen=n); self.last_ns = 0
    def push(self, ms_value):
        self.d.append(ms_value); self.last_ns = time.time_ns()
    def avg(self):
        if not self.d: return None
        if time.time_ns() - self.last_ns > 2_000_000_000: return None
        return round(sum(self.d) / len(self.d), 1)

lat_in  = RollingMs()   # TRANSIT (ts_read − ts_in producteur) = arrivée
own_lat = RollingMs()   # traitement PROPRE (conversion + maintien grille) → own_latency_ms

# ─── Config injectée (contrat plugin) ───────────────────────
CONFIG         = {config}
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"
# Genlock broadcast : la sortie du convertisseur est calée en PHASE sur la grille PTP (CLOCK_REALTIME,
# disciplinée phc2sys) à out_fps → write_ts = instant de grille, alignement epoch (pas de phase libre).
# udc reste un convertisseur de cadence (sample-and-hold de l'entrée lue par index) ; seule la PHASE de
# sortie est genlockée. off → cadence libre horloge mur héritée.
_gl = CONFIG.get("genlock", True)
GENLOCK = _gl if isinstance(_gl, bool) else str(_gl).strip().lower() in ("1", "true", "yes", "on")

def _grid_next(now_s, interval_s):
    """Prochain point de grille epoch ≥ now_s (alignement PTP). interval_s = période exacte."""
    import math as _m
    return (_m.floor(now_s / interval_s) + 1) * interval_s

def _rate_nd(v):
    """Cadence → (num, den) EXACT (fractionnaire NTSC = N*1000/1001 ; accepte \"30000/1001\")."""
    try:
        if isinstance(v, str) and "/" in v:
            a, b = v.split("/"); return int(a), int(b)
        f = float(v or 25)
    except Exception:
        return 25, 1
    n = round(f)
    if abs(f - n) < 0.01: return (n or 25), 1
    nominal = round(f * 1001.0 / 1000.0); return nominal * 1000, 1001

def _period_s(fps_v):
    """Période exacte (s) pour une cadence (gère le fractionnaire)."""
    _n, _d = _rate_nd(fps_v); return _d / _n

SHM_OUT = CONFIG.get("shm_out") or (HOSTNAME + "_udc")
inst = bobimxl.Instance()   # domaine MXL ($MXL_DOMAIN ou /dev/shm/mxl)

# ─── Tables format partagées (miroir de app/scripts.py) ─────
_CHROMA_DIV = {{"420": (2, 2), "422": (2, 1), "444": (1, 1)}}
# Profondeur du pipeline shm 8/10/12 bits (entrée ET sortie partagent la même profondeur).
BIT_DEPTH = int(CONFIG.get("bit_depth") or 8)
_DEEP = BIT_DEPTH >= 10
_BPS  = 2 if _DEEP else 1
_NP_DT = np.uint16 if _DEEP else np.uint8
_MAXV  = (1 << BIT_DEPTH) - 1
_BLACK_B = (16 << (BIT_DEPTH - 8)).to_bytes(_BPS, "little")
_NEUT_B  = (1 << (BIT_DEPTH - 1)).to_bytes(_BPS, "little")

def _norm_chroma(c):
    c = str(c or "422")
    return c if c in _CHROMA_DIV else "422"

def _bpp(chroma):
    cw, ch = _CHROMA_DIV[_norm_chroma(chroma)]
    return 1.0 + 2.0 / (cw * ch)   # 1.5 / 2.0 / 3.0

V_HEADER_SIZE = 64
V_RING_SIZE   = CONFIG.get("shm_video_ring", 10)

def _frame_size(w, h, chroma):
    cw, ch = _CHROMA_DIV[_norm_chroma(chroma)]
    return (w * h + 2 * (w // cw) * (h // ch)) * _BPS

# ─── État runtime (tout hot-mutable sous state_lock) ─────────
def _norm_out(src):
    """Normalise un format de sortie depuis un dict (params ou body /params)."""
    w = int(src.get("width") or 1280);  w -= w % 2
    h = int(src.get("height") or 720);  h -= h % 2
    fps = int(round(float(src.get("fps") or 25))) or 25
    return {{
        "width": w, "height": h, "fps": fps,
        "chroma": _norm_chroma(src.get("chroma")),
    }}

state_lock = threading.Lock()
state = {{
    "input_shm":    CONFIG.get("input_shm") or None,
    "input_format": CONFIG.get("input_format") or None,   # {{w,h,fps,chroma}} ou None
    "out":          _norm_out(CONFIG),
    "genlock":      GENLOCK,
}}

metrics_lock = threading.Lock()
metrics = {{"fps": 0.0, "frame_index": 0, "input_detected": None,
           "converting": False, "inputs_latency_ms": {{}}, "own_latency_ms": None, "plugin_version": PLUGIN_VERSION}}

bus_error = threading.Event()
def _handle_sigbus(signum, frame):
    print("SIGBUS reçu — réouverture des mmap")
    bus_error.set()
signal.signal(signal.SIGBUS, _handle_sigbus)

# ─── Serveurs HTTP : metrics 8080 + control 8082 ────────────
class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        with metrics_lock: payload = dict(metrics)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())
    def log_message(self, *a): pass

class ControlHandler(BaseHTTPRequestHandler):
    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n: return {{}}
        try: return json.loads(self.rfile.read(n).decode())
        except Exception: return {{}}

    def _reply(self, code, payload):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def do_GET(self):
        if self.path == "/state":
            with state_lock, metrics_lock:
                self._reply(200, {{
                    "input_shm":        state["input_shm"],
                    "input_format":     state["input_format"],
                    "input_detected":   metrics.get("input_detected"),
                    "out":              dict(state["out"]),
                    "shm_out":          SHM_OUT,
                    "converting":       metrics.get("converting"),
                    "fps":              metrics.get("fps"),
                    "genlock":          state["genlock"],
                    "inputs_latency_ms": dict(metrics.get("inputs_latency_ms") or {{}}),
                    "plugin_version":   PLUGIN_VERSION,
                }})
        else:
            self._reply(404, {{"error": "not found"}})

    def do_POST(self):
        body = self._read_json()
        if self.path == "/input":
            # Schéma générique {{essence, shm, format?}}. `format` = descripteur injecté
            # au câblage par l'orchestrateur (résolution/fps/chroma du producteur).
            shm = (body.get("shm") or "").strip() or None
            fmt = body.get("format") if isinstance(body.get("format"), dict) else None
            with state_lock:
                state["input_shm"] = shm
                state["input_format"] = fmt
            self._reply(200, {{"ok": True}})
        elif self.path == "/params":
            # Réglage du format de SORTIE + genlock à chaud → rebuild du pipeline interne.
            with state_lock:
                merged = dict(state["out"])
                for k in ("width", "height", "fps", "chroma"):
                    if k in (body or {{}}):
                        merged[k] = body[k]
                state["out"] = _norm_out(merged)
                if "genlock" in (body or {{}}):
                    state["genlock"] = bool(body["genlock"])
            self._reply(200, {{"ok": True}})
        else:
            self._reply(404, {{"error": "not found"}})

    def log_message(self, *a): pass

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(),
                 daemon=True).start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(),
                 daemon=True).start()

# ─── Sortie shm (recréée si la taille de frame change) ──────
out_writer = None
out_sig = None

def open_out(out):
    """(Ré)crée le Writer de sortie MXL si le format de sortie change."""
    global out_writer, out_sig
    sig = (int(out["width"]), int(out["height"]), str(out["chroma"]), BIT_DEPTH, str(out["fps"]))
    if out_writer is not None and out_sig == sig:
        return
    if out_writer is not None:
        try: out_writer.close()
        except Exception: pass
    fn, fd = _rate_nd(out["fps"])
    out_writer = bobimxl.Writer(inst, SHM_OUT, int(out["width"]), int(out["height"]),
                                str(out["chroma"]), BIT_DEPTH, fn, fd,
                                index_mode=("tai" if GENLOCK else "free"))
    out_sig = sig
    print(f"sortie MXL (re)créée {{SHM_OUT}} {{out['width']}}x{{out['height']}} {{out['chroma']}}")

out_idx = 1   # compteur de frames de sortie (1 = première valide)

def write_out(frame_bytes, frame_size, ts=None):
    global out_idx
    if out_writer is None: return
    try:
        _i, gi, vw = out_writer.open_grain()       # index tai (genlock) ou compteur libre
        vw[:len(frame_bytes)] = np.frombuffer(frame_bytes, dtype=np.uint8)
        out_writer.commit(gi)
        out_idx += 1
    except Exception:
        pass

# ─── Détection du format d'ENTRÉE ───────────────────────────
def input_layout(file_size, input_format):
    """Renvoie (in_w, in_h, in_chroma, in_fps, in_frame_size) pour le shm d'entrée.
    Priorité au descripteur injecté (input_format) ; sinon auto-détection 16:9 depuis
    la taille du shm (chroma supposé = pipeline 422)."""
    in_frame_size = (file_size - V_HEADER_SIZE) // V_RING_SIZE
    if in_frame_size <= 0:
        return None
    fmt = input_format or {{}}
    chroma = _norm_chroma(fmt.get("chroma"))
    fps = int(round(float(fmt.get("fps") or 25))) or 25
    w = int(fmt.get("width") or 0); h = int(fmt.get("height") or 0)
    bpp = _bpp(chroma)
    # Le descripteur est honoré s'il correspond EXACTEMENT au contenu du shm.
    if w > 0 and h > 0 and _frame_size(w, h, chroma) == in_frame_size:
        return w, h, chroma, fps, in_frame_size
    # Sinon : déduit en 16:9 depuis le nombre de pixels (bpp samples × octets/échantillon).
    px = int(in_frame_size / (bpp * _BPS))
    if px <= 0:
        return None
    h2 = int(round(math.sqrt(px * 9 / 16))); h2 -= h2 % 2
    w2 = (px // h2) if h2 else 0; w2 -= w2 % 2
    if w2 <= 0 or h2 <= 0:
        return None
    return w2, h2, chroma, fps, _frame_size(w2, h2, chroma)

# ─── Moteur de conversion numpy (géométrique pur) ───────────
def _resize_plane(plane, th, tw):
    """Rééchantillonnage bilinéaire, dtype-safe (uint8/uint16). plane (h,w) → (th,tw)."""
    sh, sw = plane.shape
    if sh == th and sw == tw:
        return plane
    src = plane.astype(np.float32)
    ys = (np.arange(th) + 0.5) * (sh / th) - 0.5
    xs = (np.arange(tw) + 0.5) * (sw / tw) - 0.5
    y0 = np.floor(ys).astype(np.int64); x0 = np.floor(xs).astype(np.int64)
    wy = (ys - y0).astype(np.float32); wx = (xs - x0).astype(np.float32)
    y0c = np.clip(y0, 0, sh - 1); y1c = np.clip(y0 + 1, 0, sh - 1)
    x0c = np.clip(x0, 0, sw - 1); x1c = np.clip(x0 + 1, 0, sw - 1)
    a = src[np.ix_(y0c, x0c)]; b = src[np.ix_(y0c, x1c)]
    c = src[np.ix_(y1c, x0c)]; d = src[np.ix_(y1c, x1c)]
    top = a * (1.0 - wx)[None, :] + b * wx[None, :]
    bot = c * (1.0 - wx)[None, :] + d * wx[None, :]
    res = top * (1.0 - wy)[:, None] + bot * wy[:, None]
    return res.clip(0, _MAXV).round().astype(_NP_DT)

def convert_frame(raw, in_w, in_h, in_chroma, out):
    """YUV planar (in_chroma) → YUV planar (chroma/résolution de sortie). Géométrique pur :
    on redimensionne chaque plan vers sa grille de sortie ; redimensionner les plans chroma
    vers la nouvelle grille sous-échantillonnée RÉALISE la conversion de chroma."""
    icw, ich = _CHROMA_DIV[in_chroma]
    ocw, och = _CHROMA_DIV[_norm_chroma(out["chroma"])]
    ow, oh = int(out["width"]), int(out["height"])
    yb  = in_w * in_h
    uvw, uvh = in_w // icw, in_h // ich
    uvb = uvw * uvh
    arr = np.frombuffer(raw, dtype=_NP_DT)
    if arr.size < yb + 2 * uvb:
        return None
    plane_y = arr[0:yb].reshape(in_h, in_w)
    plane_u = arr[yb:yb + uvb].reshape(uvh, uvw)
    plane_v = arr[yb + uvb:yb + 2 * uvb].reshape(uvh, uvw)
    out_y = _resize_plane(plane_y, oh, ow)
    out_u = _resize_plane(plane_u, oh // och, ow // ocw)
    out_v = _resize_plane(plane_v, oh // och, ow // ocw)
    return out_y.tobytes() + out_u.tobytes() + out_v.tobytes()

engine_gen = 0   # incrémenté à chaque (re)build : le worker s'arrête quand il change

def worker(my_gen, in_path, layout, out, out_frame_size):
    """Lit le ring d'entrée, convertit en numpy à l'arrivée des frames fraîches, et émet
    à la cadence de SORTIE (sample-and-hold) → up/down (résolution), cross (fps) et chroma.
    La conversion ne tourne qu'à l'arrivée d'une nouvelle frame ; l'émission est cadencée."""
    in_w, in_h, in_chroma, in_fps, in_frame_size = layout
    in_shm_name = os.path.basename(in_path)
    with state_lock:
        genlock = state["genlock"]
    try:
        r = bobimxl.Reader(inst, in_shm_name)
    except Exception:
        return
    last_index = -1
    cached = None
    interval = _period_s(out["fps"])          # période exacte (cadence rationnelle)
    next_t = _grid_next(time.time(), interval) if genlock else time.time()
    # Timestamp de sortie exact (arithmétique entière, pas de conversion float → ns)
    fps_num, fps_den = _rate_nd(out["fps"])
    def _grid_ns_out(k):
        return round(k * 1_000_000_000 * fps_den // fps_num)
    frame_k = 0
    last = time.time(); cnt = 0
    ts_read = None; cur_transit_ms = None   # latence : âge à la lecture + base du traitement propre
    try:
        while engine_gen == my_gen:
            got = r.get_latest()
            if got is None:
                time.sleep(0.002); continue
            fi = got[0]
            if fi != last_index:
                last_index = fi
                ts_read = time.time_ns()                                   # instant de lecture
                cur_transit_ms = (bobimxl.now_tai() - r.last_write_time()) / 1e6   # TRANSIT
                try:
                    raw = bytes(got[2])
                    conv = convert_frame(raw, in_w, in_h, in_chroma, out)
                    if conv is not None and len(conv) == out_frame_size:
                        cached = conv
                except Exception:
                    pass
            now = time.time()
            if cached is not None and now >= next_t:
                write_out(cached, out_frame_size, ts=_grid_ns_out(frame_k) if genlock else None)
                frame_k += 1
                if cur_transit_ms is not None:
                    lat_in.push(cur_transit_ms)                       # arrivée
                    own_lat.push((time.time_ns() - ts_read) / 1e6)   # conversion + maintien grille
                next_t += interval
                if next_t < now:           # on a pris du retard → recale (sur grille en genlock)
                    next_t = _grid_next(now, interval) if genlock else now + interval
                cnt += 1
                if cnt >= 25:
                    with metrics_lock:
                        metrics["fps"] = round(cnt / (now - last), 1) if now > last else 0.0
                        metrics["frame_index"] = out_idx
                        v = lat_in.avg()
                        metrics["inputs_latency_ms"] = {{in_shm_name: v}} if v is not None else {{}}
                        metrics["own_latency_ms"] = own_lat.avg()
                    last = now; cnt = 0
            time.sleep(0.002)
    finally:
        try: r.close()
        except Exception: pass

# ─── Superviseur : (re)build sur changement, noir si pas d'entrée ──
def main():
    global engine_gen
    cur_sig = None
    th_work = None
    worker_active = False
    out_frame_size = _frame_size(state["out"]["width"], state["out"]["height"],
                                 state["out"]["chroma"])
    open_out(dict(state["out"]))
    black_next = time.time()

    def teardown():
        nonlocal th_work, worker_active
        global engine_gen
        engine_gen += 1          # signale au worker courant de s'arrêter
        th_work = None
        worker_active = False
        with metrics_lock:
            metrics["inputs_latency_ms"] = {{}}
            metrics["own_latency_ms"] = None

    while True:
        if bus_error.is_set():
            bus_error.clear()
            teardown(); cur_sig = None
            time.sleep(1)
            try: open_out(dict(state["out"]))
            except Exception: pass
            continue

        with state_lock:
            in_shm = state["input_shm"]
            out = dict(state["out"])
            genlock = state["genlock"]

        out_frame_size = _frame_size(out["width"], out["height"], out["chroma"])

        # Layout d'entrée LU DU flow_def du flux MXL (source de vérité). None si non câblé / absent.
        layout = None
        in_path = f"/dev/shm/{{in_shm}}" if in_shm else None
        if in_shm:
            try:
                _r = bobimxl.Reader(inst, in_shm); _f = _r.format(); _r.close()
                if _f:
                    _fps = max(1, round(_f["fps_num"] / _f["fps_den"]))
                    layout = (_f["width"], _f["height"], _f["chroma"], _fps,
                              _frame_size(_f["width"], _f["height"], _f["chroma"]))
            except Exception:
                layout = None

        sig = (in_shm, layout, out["width"], out["height"], out["fps"], out["chroma"], genlock)

        if sig != cur_sig:
            teardown()
            try: open_out(out)
            except Exception: pass
            cur_sig = sig
            with metrics_lock:
                metrics["input_detected"] = (
                    {{"width": layout[0], "height": layout[1], "chroma": layout[2],
                      "fps": layout[3]}} if layout else None)
                metrics["converting"] = bool(layout)
            if layout:
                my_gen = engine_gen
                th_work = threading.Thread(target=worker,
                          args=(my_gen, in_path, layout, out, out_frame_size), daemon=True)
                th_work.start()
                worker_active = True
                in_w, in_h, in_chroma, in_fps, _ifs = layout
                print(f"UDC: {{in_w}}x{{in_h}} {{in_chroma}}@{{in_fps}} → "
                      f"{{out['width']}}x{{out['height']}} {{out['chroma']}}@{{out['fps']}}")
            black_next = time.time()

        # Pas de conversion active → émet du noir au format de sortie à OUT_FPS (genlock : sur grille).
        if not worker_active:
            interval = _period_s(out["fps"])      # période exacte (cadence rationnelle)
            now = time.time()
            if genlock and black_next <= now - interval:
                black_next = _grid_next(now, interval)
            if now >= black_next:
                ow, oh, oc = out["width"], out["height"], out["chroma"]
                cw, ch = _CHROMA_DIV[oc]
                black = _BLACK_B * (ow * oh) + _NEUT_B * (2 * (ow // cw) * (oh // ch))
                write_out(black, out_frame_size, ts=int(black_next * 1e9) if genlock else None)
                black_next = (black_next + interval) if genlock else (now + interval)
            time.sleep(0.005)
        else:
            time.sleep(0.2)   # le worker écrit les frames converties

main()
