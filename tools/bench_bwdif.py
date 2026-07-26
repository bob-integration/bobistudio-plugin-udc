"""Perf du désentrelaceur bwdif : noyau C vs repli numpy, sur le SCRIPT RENDU du plugin.
Cible : < 8 ms/champ 1080i (Y+Cb+Cr) — le numpy pur mesure ~40 ms (2× hors budget 50p).

Mesure le CŒUR bwdif seul (les 3 plans d'un champ → trames progressives pleines), HORS
rééchantillonnage (comme la mesure de référence 40,6 ms). 4:2:2 8 bits par défaut.

    docker run --rm --cpuset-cpus=22-23,46-47 -v /tmp/udc.py:/tmp/udc.py \
        -v .../bench_bwdif.py:/tmp/bench.py --entrypoint python3 bobi-compute:0.17 \
        /tmp/bench.py /tmp/udc.py
"""
import ast, sys, time
import numpy as np

BANNED = ("HTTPServer", "serve_forever", ".start()", "Instance(", "Writer(", "Reader(",
          "socket.", "while True", "signal.signal", "threading.Thread")


def load_ns(src):
    import bobimxl  # noqa: F401
    ns = {"__name__": "udc_bench"}
    for node in ast.parse(src).body:
        if any(b in ast.unparse(node) for b in BANNED):
            continue
        try:
            exec(compile(ast.Module([node], []), "<udc>", "exec"), ns)
        except Exception:
            pass
    return ns


def bench(ns, W=1920, H=1080, iters=200):
    dt, maxv = ns["_NP_DT"], int(ns["_MAXV"])
    fh = H // 2
    rng = np.random.default_rng(1)
    # 4:2:2 : chroma = W/2 × H (champ chroma = W/2 × fh). 3 plans par parité.
    planes = []  # (fh_plane, w_plane)
    planes.append((fh, W))            # Y
    planes.append((fh, W // 2))       # Cb (4:2:2)
    planes.append((fh, W // 2))       # Cr
    fields = {kind: {i: (rng.integers(0, maxv + 1, (h, w), np.uint32).astype(dt))
                     for i in range(4)} for kind, (h, w) in
              zip(("y", "u", "v"), planes)}

    import ctypes
    outs = {kind: np.empty((2 * h, w), dt) for kind, (h, w) in
            zip(("y", "u", "v"), planes)}
    fn_c_raw = ns["_BWDIF_FN"]
    fn_np = ns["_bwdif_plane_np"]
    native = fn_c_raw is not None
    print("noyau C chargé :", native)

    def one_c(nthreads):
        # désentrelace les 3 plans du champ n=2 (fenêtre {0,1,2,3}), parité 0.
        for kind in ("y", "u", "v"):
            g = fields[kind]; o = outs[kind]; fh_p, w_p = g[0].shape
            fn_c_raw(g[2].ctypes.data, g[1].ctypes.data, g[3].ctypes.data, g[0].ctypes.data,
                     fh_p, w_p, 0, maxv, o.ctypes.data, nthreads)

    def one_np():
        for kind in ("y", "u", "v"):
            g = fields[kind]; fn_np(g[2], g[1], g[3], g[0], 0, maxv)

    if native:
        for nt in (1, 2, 4, 6, 8, 0):
            one_c(nt); t0 = time.perf_counter()
            for _ in range(iters):
                one_c(nt)
            ms = (time.perf_counter() - t0) / iters * 1000
            lbl = "auto" if nt == 0 else str(nt)
            print("  C x%-4s %6.2f ms/champ (Y+Cb+Cr %dx%d 4:2:2 %dbit)"
                  % (lbl, ms, W, H, 16 if dt == np.uint16 else 8))
    n = max(15, iters // 12)
    one_np(); t0 = time.perf_counter()
    for _ in range(n):
        one_np()
    print("  numpy   %6.2f ms/champ (repli)" % ((time.perf_counter() - t0) / n * 1000))


src = open(sys.argv[1]).read() if len(sys.argv) > 1 else None
if src is None:
    sys.path.insert(0, "/opt/bobistudio")
    from app import plugins
    src = plugins.render_script("udc", dict(width=1920, height=1080, fps=50, chroma="422",
                                            bit_depth=8, input_shm=None), "bench")
bench(load_ns(src))
