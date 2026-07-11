# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
#
# test_integration.py — validation AUTONOME de script.py (sans orchestrateur, sans MXL) :
#   1. rendu str.format (dry-run, mêmes placeholders que plugins.render_script) + ast.parse ;
#   2. exécution du module (bobimxl STUBBÉ, main() coupé) sous resample bilinear /
#      bilinear_fast / nearest, en 8 bits et 10 bits ;
#   3. bilinear_fast ≡ bilinear OCTET-IDENTIQUE sur les chemins bandé ET whole-frame
#      (1080p→720p et 720p→1080p, 4:2:0), et repli PROPRE si le noyau est indisponible.
# Exécutable partout (contrôleur : CPU sans AVX2 → teste le REPLI ; conteneur bobi-compute
# sur nœud AVX2 → teste le noyau). Cf. bench_fused.py pour les chiffres.
import ast, os, sys, types
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = open(os.path.join(HERE, "..", "script.py")).read()

# ── 1. rendu template + ast.parse ────────────────────────────────────────────────
def render(config):
    return SRC.format(config=repr(config), hostname="udc-test", plugin_version="test")

ast.parse(render({}))
print("rendu str.format + ast.parse : OK")

# ── 2. exécution stubée ──────────────────────────────────────────────────────────
# Neutralise les serveurs HTTP du module (binds 8080/8082 répétés → bruit inutile en test).
import http.server
class _NoServer:
    def __init__(self, *a, **k): pass
    def serve_forever(self): pass
http.server.HTTPServer = _NoServer

stub = types.ModuleType("bobimxl")
stub.Instance = lambda *a, **k: object()
stub.Reader = stub.Writer = None      # jamais instanciés avant main()
stub.MXL_UNDEFINED_INDEX = (1 << 64) - 1
stub.now_tai = lambda: 0
sys.modules["bobimxl"] = stub

def load(config):
    src = render(config)
    body = src.rsplit("main()", 1)[0]     # coupe l'appel final main()
    ns = {"__name__": "udc_under_test"}
    exec(compile(body, "script.py", "exec"), ns)
    return ns

def planes(w, h, seed, dt, maxv):
    rng = np.random.default_rng(seed)
    return [rng.integers(0, maxv + 1, (h, w), dt),
            rng.integers(0, maxv + 1, (h // 2, w // 2), dt)]

def convert(ns, plane, oh, ow, banded):
    """Convertit via les primitives du module : bandé (bandes slice_h) ou whole-frame."""
    sh, sw = plane.shape
    m = ns["_plane_map"](sh, sw, oh, ow)
    if not banded:
        return ns["_resize_plane"](plane, oh, ow)
    out = np.empty((oh, ow), plane.dtype)
    sc = ns["_band_scratch"](oh, ow, sw) if (m is not None and not m["nearest"]) else None
    slice_h = ns["_out_slice_h"](oh) or oh
    for a in range(0, oh, slice_h):
        ns["_resize_band"](plane, m, a, min(a + slice_h, oh), out, sc)
    return out

for depth in (8, 10):
    dt = np.uint16 if depth >= 10 else np.uint8
    maxv = (1 << depth) - 1
    base = {"width": 1280, "height": 720, "fps": 25, "bit_depth": depth}
    ns_ref = load(dict(base, resample="bilinear"))
    ns_fast = load(dict(base, resample="bilinear_fast"))
    ns_near = load(dict(base, resample="nearest"))
    eff = ns_fast["RESAMPLE_EFFECTIVE"]
    print(f"[{depth} bits] bilinear_fast effectif = {eff} "
          f"(noyau {'chargé' if ns_fast['_FUSED_FN'] else 'indisponible → repli'})")
    assert ns_ref["RESAMPLE_EFFECTIVE"] == "bilinear" and ns_ref["_FUSED_FN"] is None
    assert eff in ("bilinear_fast", "bilinear")
    for (iw, ih, ow, oh) in ((1920, 1080, 1280, 720), (1280, 720, 1920, 1080),
                             (1920, 1080, 1920, 1080)):
        for plane, (och, ocw) in zip(planes(iw, ih, depth, dt, maxv),
                                     ((oh, ow), (oh // 2, ow // 2))):
            for banded in (True, False):
                ref = convert(ns_ref, plane, *((och, ocw)), banded)
                fast = convert(ns_fast, plane, *((och, ocw)), banded)
                near = convert(ns_near, plane, *((och, ocw)), banded)
                assert np.array_equal(ref, fast), \
                    f"{depth}b {iw}x{ih}->{ocw}x{och} banded={banded} : fast != bilinear"
                assert near.shape == ref.shape
    print(f"[{depth} bits] bilinear_fast ≡ bilinear octet-identique "
          f"(down/up/identité × bandé/whole-frame × Y/chroma) : OK")
print("test_integration : TOUT OK")
