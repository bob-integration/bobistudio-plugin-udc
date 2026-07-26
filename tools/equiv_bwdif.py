"""Équivalence OCTET du désentrelaceur bwdif : noyau C (_bwdif_plane via _BWDIF_FN) ≡ repli
numpy (_bwdif_plane_np), sur le SCRIPT RENDU du plugin (str.format), en 8/10/12 bits et pour les
deux parités, tailles réalistes + tailles de bord (fenêtre incomplète).

Méthode (modèle tools/equiv_mixer.py) : rendre le script, l'exec nœud par nœud dans un namespace
neuf (garde-fous serveurs/boucles), en extraire _bwdif_plane / _bwdif_plane_np, comparer les
octets sur une grille de champs aléatoires (dont champ FIXE et cas startup nm2=cur). Exit 0 = tout
identique. Vérifie AUSSI que le noyau C est bien chargé (sinon les deux chemins sont le MÊME numpy
et l'équivalence ne prouve rien).

⚠ À exécuter DANS l'image runtime (bobi-compute, x86_64+AVX2), le script rendu étant fourni par
l'orchestrateur :
    ./venv/bin/python -c "from app import plugins; \
        open('/tmp/udc.py','w').write(plugins.render_script('udc', CFG, 'equiv'))"
    docker run --rm -v /tmp/udc.py:/tmp/udc.py -v .../equiv_bwdif.py:/tmp/eq.py \
        --entrypoint python3 bobi-compute:0.17 /tmp/eq.py /tmp/udc.py 8
Sans argument, le script se rend lui-même via app.plugins (contrôleur) pour les 3 profondeurs.
"""
import ast, sys
import numpy as np

NEEDED = {"_bwdif_plane", "_bwdif_plane_np", "_BWDIF_FN", "_NP_DT", "_MAXV", "_DEEP"}
BANNED = ("HTTPServer", "serve_forever", ".start()", "Instance(", "Writer(", "Reader(",
          "socket.", "while True", "signal.signal", "threading.Thread")


def load_ns(src):
    import bobimxl  # noqa: F401  (le script rendu l'importe ; présent dans bobi-compute)
    tree = ast.parse(src)
    ns = {"__name__": "udc_equiv"}
    for node in tree.body:
        seg = ast.unparse(node)
        if any(b in seg for b in BANNED):
            continue
        try:
            exec(compile(ast.Module([node], []), "<udc>", "exec"), ns)
        except Exception:
            pass
    missing = NEEDED - set(ns)
    if missing:
        raise SystemExit("fonctions manquantes dans le rendu : %s" % sorted(missing))
    return ns


def check(ns):
    dt, maxv = ns["_NP_DT"], int(ns["_MAXV"])
    fn_c, fn_np = ns["_bwdif_plane"], ns["_bwdif_plane_np"]
    native = ns["_BWDIF_FN"] is not None
    rng = np.random.default_rng(20260714)
    fails = total = 0
    for (fh, w) in [(540, 64), (540, 33), (270, 48), (8, 16), (6, 8), (4, 5), (3, 7), (2, 4)]:
        for p in (0, 1):
            for trial in range(8):
                def rf():
                    return rng.integers(0, maxv + 1, (fh, w), dtype=np.uint32).astype(dt)
                cur, nm1, np1, nm2 = rf(), rf(), rf(), rf()
                if trial == 0:               # champ FIXE : nm1==np1 → tissage (résolution intégrale)
                    np1 = nm1.copy()
                if trial == 1:               # startup : nm2 = cur → td1 = 0
                    nm2 = cur.copy()
                a = fn_c(cur, nm1, np1, nm2, p, maxv)
                b = fn_np(cur, nm1, np1, nm2, p, maxv)
                total += 1
                if not np.array_equal(a, b):
                    fails += 1
                    diff = np.argwhere(a != b)
                    print("  FAIL fh=%d w=%d p=%d trial=%d ndiff=%d first=%s"
                          % (fh, w, p, trial, len(diff), diff[0]))
    return native, fails, total


srcs = ([("script fourni %sb" % (sys.argv[2] if len(sys.argv) > 2 else "?"),
          open(sys.argv[1]).read())] if len(sys.argv) > 1 else None)
if srcs is None:
    sys.path.insert(0, "/opt/bobistudio")
    from app import plugins
    base = dict(input_shm=None, width=1920, height=1080, fps=50, scan="p", chroma="422")
    srcs = [("%d bits" % b, plugins.render_script("udc", dict(base, bit_depth=b), "equiv"))
            for b in (8, 10, 12)]

total_fail = 0
for label, src in srcs:
    print("== profil", label)
    native, fails, total = check(load_ns(src))
    total_fail += fails + (0 if native else 1)
    print("  noyau C chargé :", native, "" if native else "→ ÉQUIVALENCE NON PROBANTE (repli numpy)")
    print("  %s — %d cas, %d échec(s)" % ("OK  C ≡ numpy" if not fails else "FAIL", total, fails))

print("Total échecs :", total_fail)
sys.exit(1 if total_fail else 0)
