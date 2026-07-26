# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
#
# embed_bwdif.py — régénère le blob _BWDIF_SO_B64 de script.py depuis tools/bwdif_deint.so.
# Workflow après modification de bwdif_deint.c :
#   1. builder le .so sur un hôte Debian trixie x86_64 (sh tools/build_bwdif.sh), le valider au
#      banc (tools/equiv_bwdif.py = octet-identique C vs numpy ; tools/bench_bwdif.py = perf) ;
#   2. python3 tools/embed_bwdif.py   → réécrit la section entre les marqueurs dans script.py.
# Le blob est du base64 pur (aucune accolade) → sans danger pour le template str.format.
import base64, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "script.py")
SO = os.path.join(HERE, "bwdif_deint.so")

blob = base64.b64encode(open(SO, "rb").read()).decode()
wrapped = "\n".join(blob[i:i + 96] for i in range(0, len(blob), 96))

src = open(SCRIPT).read()
pat = re.compile(r'(_BWDIF_SO_B64 = """\n).*?("""  # fin _BWDIF_SO_B64)', re.S)
new, n = pat.subn(lambda mo: mo.group(1) + wrapped + "\n" + mo.group(2), src)
if n != 1:
    sys.exit("marqueurs _BWDIF_SO_B64 introuvables dans script.py")
open(SCRIPT, "w").write(new)
print(f"blob injecté : {len(blob)} caractères base64 ({os.path.getsize(SO)} octets .so)")
