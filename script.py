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
# MODE TRANCHE (slice_mode, chantier latence sous-trame) : en cadence 1:1 et entrée
# PROGRESSIVE, la sortie est publiée BANDE PAR BANDE (commit progressif) en suivant les
# tranches du grain SOURCE (get_slice, patch mxl-planar-slices) — le bilinéaire est calculé
# PAR BANDE, octet-identique au plein. Cross-rate / entrelacé / slice_mode off → historique.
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

# ── MODE TRANCHE (chantier latence sous-trame, cf. patch mxl-planar-slices) ─────────────────
# slice_mode=true → quand la conversion est 1:1 EN CADENCE (in_fps == out_fps arrondis) et que
# l'entrée est PROGRESSIVE, le worker suit le grain de TÊTE de la source via get_slice (réveil
# à chaque commit partiel du producteur) et écrit la sortie convertie BANDE PAR BANDE avec
# commit progressif (validSlices=1..N) → l'étage UDC n'ajoute plus ~1 trame de latence, l'aval
# (multiview/TX 2110 slice) démarre sur la 1ʳᵉ bande. Convention (identique moteur/pyramide/
# multiview) : k tranches ⇔ lignes image [0, k·slice_height) valides SUR LES 3 PLANS (Y|Cb|Cr).
# La conversion de CADENCE (cross-rate) et l'entrelacé restent whole-frame ; slice_mode
# absent/False → comportement STRICTEMENT identique à l'historique (noir sans entrée compris).
_slm = CONFIG.get("slice_mode", False)
SLICE_MODE = _slm if isinstance(_slm, bool) else str(_slm).strip().lower() in ("1", "true", "yes", "on")
# Qualité du rééchantillonnage : bilinear (défaut, point fixe séparable) | nearest (repli
# qualité si le budget CPU n'est pas tenu : gather pur, ~2 ms/trame 1080p→720p). S'applique
# aux DEUX chemins (whole-frame et bandé).
_rs = str(CONFIG.get("resample") or "bilinear").strip().lower()
RESAMPLE = _rs if _rs in ("bilinear", "nearest") else "bilinear"

def _out_slice_h(oh):
    """MODE TRANCHE — slice_height de la SORTIE (même algo que pyramide _proxy_slice_h) : le
    plus petit diviseur sh de oh avec sh ≥ max(1, oh // 30) (~30 tranches ; 1080→36, 720→24).
    Aucun diviseur raisonnable (sh > oh//2, ex. hauteur première) → 0 = inéligible (whole-frame)."""
    lo = max(1, oh // 30)
    for sh in range(lo, oh // 2 + 1):
        if oh % sh == 0:
            return sh
    return 0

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
# Point fixe du rééchantillonnage (cf. _resize_band) : _FRAC bits de fraction pour les poids
# bilinéaires (10 bits en profond → quantification < 0,5 LSB à 10/12 bits), accumulateur _ACC
# SANS overflow possible : maxv·2^_FRAC + demi = 65408 < 2^16 en 8 bits, < 2^32 en profond.
_FRAC  = 10 if _DEEP else 8
_FONE  = 1 << _FRAC
_FHALF = _FONE >> 1
_ACC   = np.uint32 if _DEEP else np.uint16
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
           "converting": False, "inputs_latency_ms": {{}}, "own_latency_ms": None,
           "slice_mode": False, "plugin_version": PLUGIN_VERSION}}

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
                    "resample":         RESAMPLE,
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

def open_out(out, slice_h=0):
    """(Ré)crée le Writer de sortie MXL si le format de sortie (ou slice_height) change.
    MODE TRANCHE : slice_h > 0 → le flowDef porte slice_height, libmxl publie le grain en
    N = hauteur/slice_h tranches (commit progressif) ; 0/absent → flowDef inchangé."""
    global out_writer, out_sig
    sig = (int(out["width"]), int(out["height"]), str(out["chroma"]), BIT_DEPTH, str(out["fps"]),
           int(slice_h))
    if out_writer is not None and out_sig == sig:
        return
    if out_writer is not None:
        try: out_writer.close()
        except Exception: pass
    fn, fd = _rate_nd(out["fps"])
    out_writer = bobimxl.Writer(inst, SHM_OUT, int(out["width"]), int(out["height"]),
                                str(out["chroma"]), BIT_DEPTH, fn, fd,
                                index_mode=("tai" if GENLOCK else "free"),
                                **({{"slice_height": int(slice_h)}} if slice_h else {{}}))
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
# Bilinéaire SÉPARABLE en POINT FIXE (banc dl360-1 : le float32 4-coins ne tenait pas 1080p50 —
# own 61,9 ms whole-frame / 29,3 ms bandé). Poids quantifiés à _FRAC bits, deux passes entières
# lignes→colonnes (élimine astype(float32)/clip/round flottants). Écart vs float : ±1 LSB par
# passe d'arrondi (borné ~±2 LSB au total) — ACCEPTÉ ; l'identité 1:1 reste une copie EXACTE.
def _plane_map(sh, sw, th, tw):
    """Précalcule le mapping de rééchantillonnage d'un plan (sh,sw) → (th,tw), UNE fois par
    worker/format (pas par trame). BILINÉAIRE (défaut) : indices lignes/colonnes (y0c/y1c,
    x0c/x1c) + poids entiers POINT FIXE _ACC pré-broadcastés (w = rint(frac·2^_FRAC),
    iw = 2^_FRAC − w) — même grille ys/xs/floor/clip que l'ancien float, seule la pondération
    est quantifiée. NEAREST (repli qualité `resample`) : indices arrondis yn/xn, gather pur.
    None si la grille est inchangée (identité = simple copie) ; idy/idx = axe inchangé →
    passe sautée (exacte). `req` = ligne source requise par ligne de sortie (cf. _rows_ready)."""
    if sh == th and sw == tw:
        return None
    ys = (np.arange(th) + 0.5) * (sh / th) - 0.5
    xs = (np.arange(tw) + 0.5) * (sw / tw) - 0.5
    m = {{"idy": sh == th, "idx": sw == tw, "nearest": RESAMPLE == "nearest"}}
    if m["nearest"]:
        m["yn"] = np.clip(np.rint(ys), 0, sh - 1).astype(np.int64)
        m["xn"] = np.clip(np.rint(xs), 0, sw - 1).astype(np.int64)
        m["req"] = m["yn"]
        return m
    y0 = np.floor(ys).astype(np.int64); x0 = np.floor(xs).astype(np.int64)
    wy = np.rint((ys - y0) * _FONE).astype(_ACC)
    wx = np.rint((xs - x0) * _FONE).astype(_ACC)
    m.update(
        y0c=np.clip(y0, 0, sh - 1), y1c=np.clip(y0 + 1, 0, sh - 1),
        x0c=np.clip(x0, 0, sw - 1), x1c=np.clip(x0 + 1, 0, sw - 1),
        wy8=wy[:, None], iwy8=(_FONE - wy)[:, None],
        wx8=wx[None, :], iwx8=(_FONE - wx)[None, :])
    m["req"] = m["y1c"]   # bilinéaire : la ligne i requiert y1c[i] (une ligne de PLUS que nearest)
    return m

def _rows_ready(m, th, sr):
    """MODE TRANCHE — nb de lignes de SORTIE calculables avec sr lignes source valides : la
    ligne de sortie i requiert la ligne source req[i] (bilinéaire : y1c[i] = floor(ys[i])+1
    clampée ; nearest : yn[i]). req est monotone → searchsorted."""
    if m is None or m["idy"]:
        return min(th, int(sr))
    return int(np.searchsorted(m["req"], int(sr), side="left"))

def _band_scratch(th, tw, sw):
    """Tampons PERSISTANTS du kernel bandé (zéro allocation par bande) : dimensionnés au PLEIN
    (th lignes = cas du repli grain complet), réutilisés à chaque bande/trame (~10 Mo par worker
    en 1080p). MONO-THREAD : un scratch PAR worker, jamais partagé (sc=None → chemin allouant)."""
    return {{"g0": np.empty((th, sw), _NP_DT), "g1": np.empty((th, sw), _NP_DT),
            "r0": np.empty((th, sw), _ACC),   "r1": np.empty((th, sw), _ACC),
            "c0": np.empty((th, tw), _ACC),   "c1": np.empty((th, tw), _ACC)}}

def _resize_band(plane, m, a, b, out2d, sc=None):
    """Écrit les lignes de sortie [a, b) du plan redimensionné dans out2d (vue du grain ou
    tableau). BILINÉAIRE SÉPARABLE POINT FIXE : passe LIGNES rows = (r0·iwy + r1·wy + ½) >>
    _FRAC puis passe COLONNES res = (rows[x0]·iwx + rows[x1]·wx + ½) >> _FRAC — gather de
    LIGNES puis de colonnes, PAS de np.ix_ 2D par bande (~120 µs/appel mesuré côté multiview).
    Accumulateur _ACC (uint16 en 8 bits, uint32 en profond) : jamais d'overflow, résultat
    ≤ maxv → pas de clip. sc (scratch _band_scratch) → gathers/produits via out=/in-place,
    ZÉRO allocation ; sans sc → mêmes opérations avec temporaires (valeurs identiques).
    Le chemin PLEIN (_resize_plane) délègue ici → bande ≡ plein STRICTEMENT (array_equal)."""
    if m is None:            # identité complète : copie de lignes (exacte, pas de point fixe)
        out2d[a:b] = plane[a:b]
        return
    if m["nearest"]:         # repli qualité : gather pur lignes puis colonnes (~2 ms/trame)
        rows = plane[a:b] if m["idy"] else plane[m["yn"][a:b]]
        out2d[a:b] = rows if m["idx"] else rows[:, m["xn"]]
        return
    n = b - a
    if m["idy"]:             # grille lignes inchangée : la passe lignes est une identité exacte
        rows = plane[a:b]
    elif sc is not None:
        g0 = np.take(plane, m["y0c"][a:b], axis=0, out=sc["g0"][:n])
        g1 = np.take(plane, m["y1c"][a:b], axis=0, out=sc["g1"][:n])
        rows = np.multiply(g0, m["iwy8"][a:b], out=sc["r0"][:n])
        rows += np.multiply(g1, m["wy8"][a:b], out=sc["r1"][:n])
        rows += _FHALF; rows >>= _FRAC
    else:
        rows = plane[m["y0c"][a:b]] * m["iwy8"][a:b]   # promotion uint8/16 × _ACC → _ACC
        rows += plane[m["y1c"][a:b]] * m["wy8"][a:b]
        rows += _FHALF; rows >>= _FRAC
    if m["idx"]:             # grille colonnes inchangée : passe colonnes sautée (exacte)
        out2d[a:b] = rows
        return
    if sc is not None and not m["idy"]:   # rows = scratch _ACC → gathers colonnes sans alloc
        res = np.take(rows, m["x0c"], axis=1, out=sc["c0"][:n])
        c1  = np.take(rows, m["x1c"], axis=1, out=sc["c1"][:n])
        res *= m["iwx8"]; c1 *= m["wx8"]
        res += c1
    else:
        res = rows[:, m["x0c"]] * m["iwx8"]
        res += rows[:, m["x1c"]] * m["wx8"]
    res += _FHALF; res >>= _FRAC
    out2d[a:b] = res

_map_cache = {{}}   # (sh,sw,th,tw) → _plane_map (formats peu nombreux ; borné, cf. _get_map)

def _get_map(sh, sw, th, tw):
    """Mapping mémoïsé (le chemin historique convertit CHAQUE trame : ne pas recalculer les
    indices/poids par trame). Lecture seule après création → partage inter-threads sûr."""
    key = (sh, sw, th, tw)
    m = _map_cache.get(key)
    if m is None:
        if len(_map_cache) > 32:   # garde-fou (formats à chaud) — jamais atteint en pratique
            _map_cache.clear()
        m = _map_cache[key] = _plane_map(sh, sw, th, tw)
    return m

def _resize_plane(plane, th, tw):
    """Rééchantillonnage bilinéaire point fixe, dtype-safe (uint8/uint16). plane (h,w) → (th,tw).
    Délègue au kernel bandé sur [0, th) → strictement identique au chemin par bandes."""
    sh, sw = plane.shape
    if sh == th and sw == tw:
        return plane
    out = np.empty((th, tw), dtype=_NP_DT)
    _resize_band(plane, _get_map(sh, sw, th, tw), 0, th, out)
    return out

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

def _worker_slices(my_gen, r, in_shm_name, layout, out, out_frame_size, slice_h, genlock):
    """MODE TRANCHE (cadence 1:1, entrée progressive) : suit le grain de TÊTE de la source
    (get_slice, réveil à chaque commit partiel du producteur), convertit et écrit la sortie
    BANDE PAR BANDE directement dans la vue du grain (commit progressif validSlices=1..N),
    en maintenant AUSSI le cache whole-frame `cached` (copie de chaque bande écrite) → si
    l'entrée cale, l'émission de maintien (sample-and-hold) continue comme le chemin
    historique via write_out. Budget d'attente borné à 1,5 période : source en retard →
    repli sur le grain COMPLET précédent, commit FINAL garanti dans tous les cas."""
    global out_idx
    in_w, in_h, in_chroma, in_fps, in_frame_size = layout
    icw, ich = _CHROMA_DIV[in_chroma]
    ocw, och = _CHROMA_DIV[_norm_chroma(out["chroma"])]
    ow, oh = int(out["width"]), int(out["height"])
    uvw_i, uvh_i = in_w // icw, in_h // ich
    uvw_o, uvh_o = ow // ocw, oh // och
    ny_in = in_w * in_h; nu_in = uvw_i * uvh_i
    ysz = ow * oh * _BPS; csz = uvw_o * uvh_o * _BPS
    # Précalculs UNE fois par worker (indices/poids) — cf. _plane_map/_resize_band — + tampons
    # persistants du kernel bandé (zéro allocation par bande ; inutiles en nearest/identité).
    m_y = _plane_map(in_h, in_w, oh, ow)
    m_c = _plane_map(uvh_i, uvw_i, uvh_o, uvw_o)
    sc_y = _band_scratch(oh, ow, in_w) if (m_y is not None and not m_y["nearest"]) else None
    sc_c = _band_scratch(uvh_o, uvw_o, uvw_i) if (m_c is not None and not m_c["nearest"]) else None
    # Cache whole-frame (sample-and-hold) : mêmes vues par plan que le grain de sortie.
    cache_buf = np.zeros(out_frame_size, dtype=np.uint8)
    c_y = cache_buf[:ysz].view(_NP_DT).reshape(oh, ow)
    c_u = cache_buf[ysz:ysz + csz].view(_NP_DT).reshape(uvh_o, uvw_o)
    c_v = cache_buf[ysz + csz:ysz + 2 * csz].view(_NP_DT).reshape(uvh_o, uvw_o)
    cached = None
    last_index = -1
    interval = _period_s(out["fps"])          # période exacte (cadence rationnelle)
    next_t = _grid_next(time.time(), interval) if genlock else time.time()
    fps_num, fps_den = _rate_nd(out["fps"])
    def _grid_ns_out(k):
        return round(k * 1_000_000_000 * fps_den // fps_num)
    frame_k = 0
    last = time.time(); cnt = 0
    with metrics_lock:
        metrics["slice_mode"] = True

    def _bump(now):
        nonlocal cnt, last
        cnt += 1
        if cnt >= 25:
            with metrics_lock:
                metrics["fps"] = round(cnt / (now - last), 1) if now > last else 0.0
                metrics["frame_index"] = out_idx
                v = lat_in.avg()
                metrics["inputs_latency_ms"] = {{in_shm_name: v}} if v is not None else {{}}
                metrics["own_latency_ms"] = own_lat.avg()
            last = now; cnt = 0

    while engine_gen == my_gen:
        h = r.head_index()
        if h != bobimxl.MXL_UNDEFINED_INDEX and h != last_index:
            ts_read = time.time_ns()                                        # instant de lecture
            cur_transit_ms = (bobimxl.now_tai() - r.last_write_time()) / 1e6   # TRANSIT
            # 1ʳᵉ tranche du grain de tête ; flux sans le patch slices (ou tête à peine
            # réclamée) → repli get_latest (grain complet, boucle dégénérée sans attente).
            got = r.get_slice(h, 1, timeout_ns=2_000_000)
            if got is None:
                got = r.get_latest()
            if got is None or got[0] == last_index:
                time.sleep(0.002); continue
            idx, gi_s = got[0], got[1]
            try:
                # Vues ZÉRO-COPIE sur le payload source (jamais lu au-delà des tranches
                # valides — attente ciblée plus bas ; SIGBUS couvre la recréation du flux).
                sarr = got[2][:in_frame_size].view(_NP_DT)
                y0 = sarr[:ny_in].reshape(in_h, in_w)
                u0 = sarr[ny_in:ny_in + nu_in].reshape(uvh_i, uvw_i)
                v0 = sarr[ny_in + nu_in:ny_in + 2 * nu_in].reshape(uvh_i, uvw_i)
                _gx, gi_o, vw_o = out_writer.open_grain()   # index tai (genlock) / libre
            except Exception:
                last_index = idx; time.sleep(0.002); continue
            g_y = vw_o[:ysz].view(_NP_DT).reshape(oh, ow)
            g_u = vw_o[ysz:ysz + csz].view(_NP_DT).reshape(uvh_o, uvw_o)
            g_v = vw_o[ysz + csz:ysz + 2 * csz].view(_NP_DT).reshape(uvh_o, uvw_o)

            def _emit_upto(a, upto):
                """Écrit le DELTA de lignes de sortie [a, b) (b = upto arrondi au multiple
                de lignes chroma entières) dans le grain + copie dans le cache. Renvoie b."""
                b = min(oh, int(upto)); b -= b % och
                if b <= a:
                    return a
                _resize_band(y0, m_y, a, b, g_y, sc_y)
                ca, cb = a // och, b // och
                if cb > ca:
                    _resize_band(u0, m_c, ca, cb, g_u, sc_c)
                    _resize_band(v0, m_c, ca, cb, g_v, sc_c)
                c_y[a:b] = g_y[a:b]           # cache sample-and-hold (~memcpy de la bande)
                if cb > ca:
                    c_u[ca:cb] = g_u[ca:cb]; c_v[ca:cb] = g_v[ca:cb]
                return b

            total = max(1, int(gi_s.totalSlices or 1))
            islh = max(1, in_h // total)      # lignes source par tranche (tranches égales)
            valid = max(1, int(gi_s.validSlices or 1))
            # Budget d'attente TOTAL ≈ 1,5 période : une source en retard ne bloque jamais
            # la sortie au-delà d'une demi-trame après le nominal.
            deadl = time.monotonic_ns() + int(1.5e9 * interval)
            wait_ns = 0     # cumul des ATTENTES get_slice — EXCLUES de own_latency_ms
            written = 0; k_done = 0
            try:
                for j in range(1, total + 1):
                    if j > valid:
                        left = deadl - time.monotonic_ns()
                        _w0 = time.monotonic_ns()
                        g = (r.get_slice(idx, j, timeout_ns=max(1, left)) if left > 0 else None)
                        wait_ns += time.monotonic_ns() - _w0
                        if g is not None:
                            valid = max(j, int(g[1].validSlices or j))
                        else:
                            # Budget épuisé / producteur en retard → compléter la sortie
                            # depuis le grain COMPLET précédent si dispo (léger tearing
                            # d'UNE image) ; sinon les lignes déjà écrites restent. Le
                            # commit FINAL est garanti par le finally.
                            gp = r.get(idx - 1, timeout_ns=2_000_000) if idx > 0 else None
                            if gp is not None:
                                try:
                                    arrp = gp[2][:in_frame_size].view(_NP_DT)
                                    y0 = arrp[:ny_in].reshape(in_h, in_w)
                                    u0 = arrp[ny_in:ny_in + nu_in].reshape(uvh_i, uvw_i)
                                    v0 = arrp[ny_in + nu_in:ny_in + 2 * nu_in].reshape(uvh_i, uvw_i)
                                    written = _emit_upto(written, oh)
                                except Exception:
                                    pass
                            break
                    # Tranche source j dispo : lignes source [0, sr) valides sur les 3 plans
                    # → delta de lignes de SORTIE désormais calculables (bilinéaire : la ligne
                    # de sortie i requiert la ligne source y1c[i], cf. _rows_ready), borné par
                    # les lignes CHROMA source garanties (sc = sr // ich, plancher conservateur).
                    sr = min(in_h, j * islh)
                    n_y = _rows_ready(m_y, oh, sr)
                    n_c = _rows_ready(m_c, uvh_o, sr // ich)
                    written = _emit_upto(written, min(n_y, n_c * och))
                    if j < total and written // slice_h > k_done:
                        k_done = written // slice_h
                        out_writer.commit(gi_o, valid_slices=k_done)   # réveille l'aval
            finally:
                # Commit FINAL TOUJOURS (un grain laissé partiel ne serait jamais lisible
                # par un consommateur whole-frame).
                try: out_writer.commit(gi_o, valid_slices=None)
                except Exception: pass
            out_idx += 1
            cached = cache_buf
            last_index = idx
            frame_k += 1
            now = time.time()
            if cur_transit_ms is not None:
                lat_in.push(cur_transit_ms)                       # arrivée
            # own = travail de conversion SANS les attentes get_slice (suivi du fil ≈ période) —
            # même contrat que pyramide : l'orchestrateur y lit la SATURATION, pas le suivi.
            own_lat.push((time.time_ns() - ts_read - wait_ns) / 1e6)
            # ré-arme le maintien : prochain point de grille (+ demi-période de grâce plus bas,
            # pour laisser la trame 1:1 suivante arriver avant de doubler en sample-and-hold).
            next_t = _grid_next(now, interval) if genlock else now + interval
            _bump(now)
            continue
        # Pas de nouvelle tête : maintien sample-and-hold à la cadence de sortie (comme le
        # chemin historique), déclenché demi-période APRÈS le point de grille manqué.
        now = time.time()
        if cached is not None and now >= next_t + 0.5 * interval:
            write_out(cached, out_frame_size, ts=_grid_ns_out(frame_k) if genlock else None)
            frame_k += 1
            next_t += interval
            if next_t < now:           # on a pris du retard → recale (sur grille en genlock)
                next_t = _grid_next(now, interval) if genlock else now + interval
            _bump(now)
        time.sleep(0.002)

def worker(my_gen, in_path, layout, out, out_frame_size, slice_h=0):
    """Lit le ring d'entrée, convertit en numpy à l'arrivée des frames fraîches, et émet
    à la cadence de SORTIE (sample-and-hold) → up/down (résolution), cross (fps) et chroma.
    La conversion ne tourne qu'à l'arrivée d'une nouvelle frame ; l'émission est cadencée.
    slice_h > 0 (MODE TRANCHE, éligibilité vérifiée par main) → délègue à _worker_slices."""
    in_w, in_h, in_chroma, in_fps, in_frame_size = layout
    in_shm_name = os.path.basename(in_path)
    with state_lock:
        genlock = state["genlock"]
    try:
        r = bobimxl.Reader(inst, in_shm_name)
    except Exception:
        return
    if slice_h > 0:
        try:
            _worker_slices(my_gen, r, in_shm_name, layout, out, out_frame_size, slice_h, genlock)
        finally:
            try: r.close()
            except Exception: pass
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
            metrics["slice_mode"] = False   # re-posé à True par _worker_slices si actif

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
        in_prog = True
        in_path = f"/dev/shm/{{in_shm}}" if in_shm else None
        if in_shm:
            try:
                _r = bobimxl.Reader(inst, in_shm); _f = _r.format(); _r.close()
                if _f:
                    _fps = max(1, round(_f["fps_num"] / _f["fps_den"]))
                    layout = (_f["width"], _f["height"], _f["chroma"], _fps,
                              _frame_size(_f["width"], _f["height"], _f["chroma"]))
                    in_prog = not str(_f.get("interlace_mode")
                                      or "progressive").startswith("interlaced")
            except Exception:
                layout = None

        # MODE TRANCHE : éligibilité — cadence 1:1 (in_fps == out_fps arrondis), entrée
        # PROGRESSIVE et hauteur de sortie découpable (_out_slice_h). Sinon slice_h = 0 →
        # chemin historique STRICTEMENT inchangé (flowDef de sortie sans slice_height).
        slice_h = 0
        if SLICE_MODE and layout is not None and in_prog and int(layout[3]) == int(out["fps"]):
            slice_h = _out_slice_h(int(out["height"]))

        sig = (in_shm, layout, out["width"], out["height"], out["fps"], out["chroma"], genlock,
               slice_h)

        if sig != cur_sig:
            teardown()
            try: open_out(out, slice_h)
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
                          args=(my_gen, in_path, layout, out, out_frame_size, slice_h),
                          daemon=True)
                th_work.start()
                worker_active = True
                in_w, in_h, in_chroma, in_fps, _ifs = layout
                print(f"UDC: {{in_w}}x{{in_h}} {{in_chroma}}@{{in_fps}} → "
                      f"{{out['width']}}x{{out['height']}} {{out['chroma']}}@{{out['fps']}}"
                      + (f" [tranches sh={{slice_h}}]" if slice_h else ""))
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
