# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

# ─────────────────────────────────────────────────────────────────────────────
# UDC plugin — Up/Down/Cross converter. Adapte n'importe quelle entrée vidéo du
# pipeline MXL vers un format de SORTIE cible : résolution (up/down), frame rate
# (cross), chroma (4:2:0/4:2:2/4:4:4) et colorimétrie. Moteur ffmpeg rawvideo→rawvideo.
#   Entrée : input_shm (câblable à chaud) ; le format d'entrée est INJECTÉ au câblage
#            (input_format), avec repli auto-détection depuis la taille du shm.
#   Sortie : {hostname}_udc ; format réglable À CHAUD via :8082/params.
#   HDR / tone-mapping : hors périmètre (la colorimétrie ne pose que les flags de
#   signalisation). Point d'extension : ajouter un filtre zscale/tonemap ici.
#
# Template str.format : SEULS {config} / {hostname} / {plugin_version} sont des
# placeholders. TOUTE autre accolade littérale doit être doublée {{ }}.
# ─────────────────────────────────────────────────────────────────────────────
import mmap, struct, time, threading, json, os, signal, subprocess, math
from collections import deque
from http.server import HTTPServer, BaseHTTPRequestHandler

# ─── Config injectée (contrat plugin) ───────────────────────
CONFIG         = {config}
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

SHM_OUT = CONFIG.get("shm_out") or (HOSTNAME + "_udc")

# ─── Tables format partagées (miroir de app/scripts.py) ─────
_CHROMA_DIV = {{"420": (2, 2), "422": (2, 1), "444": (1, 1)}}
_PIX_FMT    = {{"420": "yuv420p", "422": "yuv422p", "444": "yuv444p"}}
# Profondeur du pipeline shm 8/10/12 bits (entrée ET sortie partagent la même profondeur).
BIT_DEPTH = int(CONFIG.get("bit_depth") or 8)
_DEEP = BIT_DEPTH >= 10
_BPS  = 2 if _DEEP else 1
_SUF  = (("12le" if BIT_DEPTH >= 12 else "10le") if _DEEP else "")
_BLACK_B = (16 << (BIT_DEPTH - 8)).to_bytes(_BPS, "little")
_NEUT_B  = (1 << (BIT_DEPTH - 1)).to_bytes(_BPS, "little")

def _pixfmt(chroma):
    return _PIX_FMT[_norm_chroma(chroma)] + _SUF
# Colorimétrie nommée → (primaries, trc, colorspace) ffmpeg. "" = auto.
_COLO = {{
    "709":     ("bt709",    "bt709",        "bt709"),
    "2020":    ("bt2020",   "bt2020-10",    "bt2020nc"),
    "2020pq":  ("bt2020",   "smpte2084",    "bt2020nc"),
    "2020hlg": ("bt2020",   "arib-std-b67", "bt2020nc"),
    "601":     ("smpte170m", "bt709",       "smpte170m"),
}}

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
        "colorimetry": str(src.get("colorimetry") or "709").strip().lower(),
    }}

state_lock = threading.Lock()
state = {{
    "input_shm":    CONFIG.get("input_shm") or None,
    "input_format": CONFIG.get("input_format") or None,   # {{w,h,fps,chroma}} ou None
    "out":          _norm_out(CONFIG),
}}

metrics_lock = threading.Lock()
metrics = {{"fps": 0.0, "frame_index": 0, "input_detected": None,
           "converting": False, "plugin_version": PLUGIN_VERSION}}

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
                    "input_shm":      state["input_shm"],
                    "input_format":   state["input_format"],
                    "input_detected": metrics.get("input_detected"),
                    "out":            dict(state["out"]),
                    "shm_out":        SHM_OUT,
                    "converting":     metrics.get("converting"),
                    "fps":            metrics.get("fps"),
                    "plugin_version": PLUGIN_VERSION,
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
            # Réglage du format de SORTIE à chaud → rebuild du pipeline interne.
            with state_lock:
                merged = dict(state["out"])
                for k in ("width", "height", "fps", "chroma", "colorimetry"):
                    if k in (body or {{}}):
                        merged[k] = body[k]
                state["out"] = _norm_out(merged)
            self._reply(200, {{"ok": True}})
        else:
            self._reply(404, {{"error": "not found"}})

    def log_message(self, *a): pass

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(),
                 daemon=True).start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(),
                 daemon=True).start()

# ─── Sortie shm (recréée si la taille de frame change) ──────
out_f = None
out_mmap = None
out_total = 0

def open_out(frame_size):
    """(Ré)ouvre /dev/shm/SHM_OUT dimensionné pour `frame_size`."""
    global out_f, out_mmap, out_total
    total = V_HEADER_SIZE + V_RING_SIZE * frame_size
    if out_mmap is not None and out_total == total:
        return
    if out_mmap is not None:
        try: out_mmap.close(); out_f.close()
        except Exception: pass
    path = f"/dev/shm/{{SHM_OUT}}"
    with open(path, "wb") as f:
        f.write(b"\x00" * total)
    out_f = open(path, "r+b")
    out_mmap = mmap.mmap(out_f.fileno(), total)
    out_total = total
    print(f"sortie (re)créée {{path}} frame={{frame_size}}")

out_idx = 1   # compteur de frames de sortie (1 = première valide)

def write_out(frame_bytes, frame_size):
    global out_idx
    if out_mmap is None: return
    slot = out_idx % V_RING_SIZE
    off = V_HEADER_SIZE + slot * frame_size
    try:
        out_mmap[off:off + frame_size] = frame_bytes
        out_mmap[0:16] = struct.pack("QQ", out_idx, time.time_ns())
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

# ─── Moteur de conversion ffmpeg ────────────────────────────
def build_ffmpeg(in_w, in_h, in_chroma, in_fps, out):
    """rawvideo(in) → scale/fps/pix_fmt/color → rawvideo(out) sur stdout."""
    out_pix = _pixfmt(out["chroma"])
    vf = []
    if (out["width"], out["height"]) != (in_w, in_h):
        vf.append(f"scale={{out['width']}}:{{out['height']}}:flags=bicubic")
    if out["fps"] != in_fps:
        vf.append(f"fps={{out['fps']}}")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", _pixfmt(in_chroma),
           "-s", f"{{in_w}}x{{in_h}}", "-r", str(in_fps), "-i", "pipe:0"]
    if vf:
        cmd += ["-vf", ",".join(vf)]
    cmd += ["-pix_fmt", out_pix]
    colo = _COLO.get(out["colorimetry"])
    if colo:
        cmd += ["-color_primaries", colo[0], "-color_trc", colo[1], "-colorspace", colo[2]]
    cmd += ["-f", "rawvideo", "pipe:1"]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)

engine_gen = 0   # incrémenté à chaque (re)build : les threads enfants s'arrêtent quand il change

def feeder(my_gen, proc, in_path, in_frame_size):
    """Lit le ring d'entrée et pousse les frames fraîches dans ffmpeg stdin."""
    f = m = None
    try:
        f = open(in_path, "r+b")
        m = mmap.mmap(f.fileno(), os.path.getsize(in_path), prot=mmap.PROT_READ)
    except Exception:
        return
    last_index = 0
    try:
        while engine_gen == my_gen and proc.poll() is None:
            try:
                fi, ts = struct.unpack("QQ", m[0:16])
            except Exception:
                break
            if fi != 0 and fi > last_index:
                last_index = fi
                slot = fi % V_RING_SIZE
                off = V_HEADER_SIZE + slot * in_frame_size
                try:
                    proc.stdin.write(bytes(m[off:off + in_frame_size]))
                    proc.stdin.flush()
                except Exception:
                    break
            else:
                time.sleep(0.002)
    finally:
        try: m.close(); f.close()
        except Exception: pass

def reader(my_gen, proc, out_frame_size):
    """Lit les frames converties de ffmpeg stdout → ring de sortie."""
    last = time.time(); cnt = 0
    while engine_gen == my_gen and proc.poll() is None:
        try:
            buf = proc.stdout.read(out_frame_size)
        except Exception:
            break
        if not buf or len(buf) < out_frame_size:
            break
        write_out(buf, out_frame_size)
        cnt += 1
        if cnt >= 25:
            now = time.time()
            with metrics_lock:
                metrics["fps"] = round(cnt / (now - last), 1) if now > last else 0.0
                metrics["frame_index"] = out_idx
            last = now; cnt = 0

# ─── Superviseur : (re)build sur changement, noir si pas d'entrée ──
def main():
    global engine_gen
    cur_sig = None
    proc = None
    th_feed = th_read = None
    out_frame_size = _frame_size(state["out"]["width"], state["out"]["height"],
                                 state["out"]["chroma"])
    open_out(out_frame_size)
    black_next = time.time()

    def teardown():
        nonlocal proc, th_feed, th_read
        global engine_gen
        engine_gen += 1
        if proc is not None:
            try: proc.kill()
            except Exception: pass
            proc = None
        th_feed = th_read = None

    while True:
        if bus_error.is_set():
            bus_error.clear()
            teardown(); cur_sig = None
            time.sleep(1)
            try: open_out(out_frame_size)
            except Exception: pass
            continue

        with state_lock:
            in_shm = state["input_shm"]
            in_fmt = dict(state["input_format"]) if state["input_format"] else None
            out = dict(state["out"])

        out_frame_size = _frame_size(out["width"], out["height"], out["chroma"])

        # Layout d'entrée (None si non câblé / shm absent)
        layout = None
        in_path = f"/dev/shm/{{in_shm}}" if in_shm else None
        if in_path and os.path.exists(in_path) and os.path.getsize(in_path) > V_HEADER_SIZE:
            layout = input_layout(os.path.getsize(in_path), in_fmt)

        sig = (in_shm, layout, out["width"], out["height"], out["fps"],
               out["chroma"], out["colorimetry"])
        proc_dead = proc is not None and proc.poll() is not None

        if sig != cur_sig or proc_dead:
            teardown()
            try: open_out(out_frame_size)
            except Exception: pass
            cur_sig = sig
            with metrics_lock:
                metrics["input_detected"] = (
                    {{"width": layout[0], "height": layout[1], "chroma": layout[2],
                      "fps": layout[3]}} if layout else None)
                metrics["converting"] = bool(layout)
            if layout:
                in_w, in_h, in_chroma, in_fps, in_frame_size = layout
                try:
                    proc = build_ffmpeg(in_w, in_h, in_chroma, in_fps, out)
                    my_gen = engine_gen
                    th_feed = threading.Thread(target=feeder,
                              args=(my_gen, proc, in_path, in_frame_size), daemon=True)
                    th_read = threading.Thread(target=reader,
                              args=(my_gen, proc, out_frame_size), daemon=True)
                    th_feed.start(); th_read.start()
                    print(f"UDC: {{in_w}}x{{in_h}} {{in_chroma}}@{{in_fps}} → "
                          f"{{out['width']}}x{{out['height']}} {{out['chroma']}}@{{out['fps']}}")
                except Exception as e:
                    print(f"UDC: échec ffmpeg : {{e}}")
                    proc = None
            black_next = time.time()

        # Pas de conversion active → émet du noir au format de sortie à OUT_FPS.
        if proc is None or proc.poll() is not None:
            interval = 1.0 / max(1, out["fps"])
            now = time.time()
            if now >= black_next:
                ow, oh, oc = out["width"], out["height"], out["chroma"]
                cw, ch = _CHROMA_DIV[oc]
                black = _BLACK_B * (ow * oh) + _NEUT_B * (2 * (ow // cw) * (oh // ch))
                write_out(black, out_frame_size)
                black_next = now + interval
            time.sleep(0.005)
        else:
            time.sleep(0.2)   # le thread reader écrit les frames converties

main()
