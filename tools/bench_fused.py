# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
#
# bench_fused.py — microbench AUTONOME du noyau bilinéaire de l'UDC : chemin numpy actuel
# (point fixe séparable, 2 passes + scratch, copie conforme de script.py 0.6.0) vs noyau C
# FUSIONNÉ (tools/fused_resize.c, passes lignes/colonnes fusionnées par ligne de sortie).
#
# Exécutable dans un conteneur bobi-compute existant, SANS rien déployer :
#   scp tools/{bench_fused.py,fused_resize.c,build_fused.sh} root@<node>:/root/benchfused/
#   ssh root@<node> 'cd /root/benchfused && sh build_fused.sh &&
#     docker run --rm --entrypoint python3 --cpuset-cpus=2 --network none \
#       -v /root/benchfused:/bench:ro bobi-compute:0.9 /bench/bench_fused.py'
# (--cpuset-cpus serré = simule un nœud chargé : le worker udc est mono-thread épinglé.)
#
# Cas réels : 1080p→720p et 720p→1080p, uint8 planar 4:2:0, chemin BANDÉ (bandes de sortie
# _out_slice_h : 36 lignes en sortie 1080, 24 en sortie 720) + chemin whole-frame en référence.
# Valide d'abord l'égalité OCTET-IDENTIQUE numpy vs C (même arithmétique point fixe).
import ctypes, os, time, statistics
import numpy as np

FRAC = 8                       # 8 bits (uint8) — même constante que script.py
FONE = 1 << FRAC
FHALF = FONE >> 1
ACC = np.uint16
DT = np.uint8

# ── copie conforme du chemin numpy de script.py 0.6.0 ───────────────────────────
def _plane_map(sh, sw, th, tw):
    if sh == th and sw == tw:
        return None
    ys = (np.arange(th) + 0.5) * (sh / th) - 0.5
    xs = (np.arange(tw) + 0.5) * (sw / tw) - 0.5
    m = {"idy": sh == th, "idx": sw == tw, "nearest": False}
    y0 = np.floor(ys).astype(np.int64); x0 = np.floor(xs).astype(np.int64)
    wy = np.rint((ys - y0) * FONE).astype(ACC)
    wx = np.rint((xs - x0) * FONE).astype(ACC)
    m.update(
        y0c=np.clip(y0, 0, sh - 1), y1c=np.clip(y0 + 1, 0, sh - 1),
        x0c=np.clip(x0, 0, sw - 1), x1c=np.clip(x0 + 1, 0, sw - 1),
        wy8=wy[:, None], iwy8=(FONE - wy)[:, None],
        wx8=wx[None, :], iwx8=(FONE - wx)[None, :])
    m["req"] = m["y1c"]
    return m

def _band_scratch(th, tw, sw):
    return {"g0": np.empty((th, sw), DT), "g1": np.empty((th, sw), DT),
            "r0": np.empty((th, sw), ACC), "r1": np.empty((th, sw), ACC),
            "c0": np.empty((th, tw), ACC), "c1": np.empty((th, tw), ACC)}

def _resize_band(plane, m, a, b, out2d, sc=None):
    if m is None:
        out2d[a:b] = plane[a:b]; return
    n = b - a
    if m["idy"]:
        rows = plane[a:b]
    elif sc is not None:
        g0 = np.take(plane, m["y0c"][a:b], axis=0, out=sc["g0"][:n])
        g1 = np.take(plane, m["y1c"][a:b], axis=0, out=sc["g1"][:n])
        rows = np.multiply(g0, m["iwy8"][a:b], out=sc["r0"][:n])
        rows += np.multiply(g1, m["wy8"][a:b], out=sc["r1"][:n])
        rows += FHALF; rows >>= FRAC
    else:
        rows = plane[m["y0c"][a:b]] * m["iwy8"][a:b]
        rows += plane[m["y1c"][a:b]] * m["wy8"][a:b]
        rows += FHALF; rows >>= FRAC
    if m["idx"]:
        out2d[a:b] = rows; return
    if sc is not None and not m["idy"]:
        res = np.take(rows, m["x0c"], axis=1, out=sc["c0"][:n])
        c1 = np.take(rows, m["x1c"], axis=1, out=sc["c1"][:n])
        res *= m["iwx8"]; c1 *= m["wx8"]
        res += c1
    else:
        res = rows[:, m["x0c"]] * m["iwx8"]
        res += rows[:, m["x1c"]] * m["wx8"]
    res += FHALF; res >>= FRAC
    out2d[a:b] = res

def _out_slice_h(oh):
    lo = max(1, oh // 30)
    for sh in range(lo, oh // 2 + 1):
        if oh % sh == 0:
            return sh
    return 0

# ── noyau C fusionné (ctypes) ────────────────────────────────────────────────────
_here = os.path.dirname(os.path.abspath(__file__))
lib = ctypes.CDLL(os.path.join(_here, "fused_resize.so"))
_i32p = np.ctypeslib.ndpointer(np.int32, flags="C_CONTIGUOUS")
_u32p = np.ctypeslib.ndpointer(np.uint32, flags="C_CONTIGUOUS")
lib.fused_resize_u8.restype = ctypes.c_int
lib.fused_resize_u8.argtypes = [
    np.ctypeslib.ndpointer(np.uint8, flags="C_CONTIGUOUS"),
    ctypes.c_int64, ctypes.c_int64,
    np.ctypeslib.ndpointer(np.uint8, flags="C_CONTIGUOUS"),
    ctypes.c_int64, ctypes.c_int64, ctypes.c_int64, ctypes.c_int64,
    _i32p, _i32p, _u32p, _i32p, _i32p, _u32p,
    ctypes.c_int32, ctypes.c_int32, ctypes.c_int32, _u32p]

def c_map(m, sh, sw, th, tw):
    """Mappings de _plane_map recompactés pour le C (int32/uint32 contigus)."""
    z = np.zeros(1, np.int32); zu = np.zeros(1, np.uint32)
    if m is None:
        return dict(y0=z, y1=z, wy=zu, x0=z, x1=z, wx=zu, idy=1, idx=1,
                    rowbuf=np.empty(sw, np.uint32))
    return dict(
        y0=(z if m["idy"] else np.ascontiguousarray(m["y0c"], np.int32)),
        y1=(z if m["idy"] else np.ascontiguousarray(m["y1c"], np.int32)),
        wy=(zu if m["idy"] else np.ascontiguousarray(m["wy8"].ravel(), np.uint32)),
        x0=(z if m["idx"] else np.ascontiguousarray(m["x0c"], np.int32)),
        x1=(z if m["idx"] else np.ascontiguousarray(m["x1c"], np.int32)),
        wx=(zu if m["idx"] else np.ascontiguousarray(m["wx8"].ravel(), np.uint32)),
        idy=int(m["idy"]), idx=int(m["idx"]), rowbuf=np.empty(sw, np.uint32))

def fused_band(plane, cm, a, b, out2d):
    sh, sw = plane.shape; th, tw = out2d.shape
    r = lib.fused_resize_u8(plane, sh, sw, out2d, th, tw, a, b,
                            cm["y0"], cm["y1"], cm["wy"], cm["x0"], cm["x1"], cm["wx"],
                            FRAC, cm["idy"], cm["idx"], cm["rowbuf"])
    assert r == 0

# ── scénarios ────────────────────────────────────────────────────────────────────
def frame_planes(w, h, seed):
    rng = np.random.default_rng(seed)
    return (rng.integers(0, 256, (h, w), np.uint8),
            rng.integers(0, 256, (h // 2, w // 2), np.uint8),
            rng.integers(0, 256, (h // 2, w // 2), np.uint8))

def run_case(name, iw, ih, ow, oh, n_frames=150):
    slice_h = _out_slice_h(oh)
    y_in, u_in, v_in = frame_planes(iw, ih, 42)
    m_y = _plane_map(ih, iw, oh, ow)
    m_c = _plane_map(ih // 2, iw // 2, oh // 2, ow // 2)
    sc_y = _band_scratch(oh, ow, iw)
    sc_c = _band_scratch(oh // 2, ow // 2, iw // 2)
    cm_y = c_map(m_y, ih, iw, oh, ow)
    cm_c = c_map(m_c, ih // 2, iw // 2, oh // 2, ow // 2)
    out_np = {k: np.empty(s, np.uint8) for k, s in
              (("y", (oh, ow)), ("u", (oh // 2, ow // 2)), ("v", (oh // 2, ow // 2)))}
    out_c = {k: np.empty_like(a) for k, a in out_np.items()}
    bands = [(a, min(a + slice_h, oh)) for a in range(0, oh, slice_h)]

    def np_frame():
        for a, b in bands:
            _resize_band(y_in, m_y, a, b, out_np["y"], sc_y)
            _resize_band(u_in, m_c, a // 2, b // 2, out_np["u"], sc_c)
            _resize_band(v_in, m_c, a // 2, b // 2, out_np["v"], sc_c)

    def c_frame():
        for a, b in bands:
            fused_band(y_in, cm_y, a, b, out_c["y"])
            fused_band(u_in, cm_c, a // 2, b // 2, out_c["u"])
            fused_band(v_in, cm_c, a // 2, b // 2, out_c["v"])

    # Validation : octet-identique (même arithmétique point fixe)
    np_frame(); c_frame()
    ok = all(np.array_equal(out_np[k], out_c[k]) for k in out_np)
    assert ok, f"{name}: sortie C != numpy"

    def bench(fn):
        for _ in range(10): fn()                     # warmup
        ts = []
        for _ in range(n_frames):
            t0 = time.perf_counter_ns(); fn(); ts.append((time.perf_counter_ns() - t0) / 1e6)
        return statistics.median(ts), max(ts)

    tn, tn_max = bench(np_frame)
    tc, tc_max = bench(c_frame)
    print(f"{name}  (bandes de {slice_h} lignes de sortie, {len(bands)} bandes, "
          f"validation octet-identique OK)")
    print(f"  numpy 0.6.0 : {tn:7.2f} ms/trame (max {tn_max:6.2f})  = {1000/tn:6.1f} fps")
    print(f"  C fusionné  : {tc:7.2f} ms/trame (max {tc_max:6.2f})  = {1000/tc:6.1f} fps"
          f"   gain ×{tn/tc:.1f}")

if __name__ == "__main__":
    print(f"numpy {np.__version__} — cpus visibles: {len(os.sched_getaffinity(0))} — "
          f"abi noyau: {lib.fused_abi_version()}")
    run_case("1080p -> 720p (down, 4:2:0 uint8)", 1920, 1080, 1280, 720)
    run_case("720p -> 1080p (up,   4:2:0 uint8)", 1280, 720, 1920, 1080)
    run_case("1080p -> 1080p (identite, copie)  ", 1920, 1080, 1920, 1080)
