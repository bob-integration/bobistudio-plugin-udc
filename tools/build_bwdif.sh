#!/bin/sh
# Build du désentrelaceur bwdif → tools/bwdif_deint.so (x86_64, glibc de la machine de build).
# À builder sur un hôte Debian trixie (= glibc 2.41 de l'image bobi-compute) ou plus ancien.
# -mavx2 : safe sur toute la flotte (Xeon Scalable Gen10/6240R) ; PAS de -march=native
# (le .so est distribué, il doit charger sur tous les nœuds — cf. gardes AVX2 runtime dans script.py).
set -e
cd "$(dirname "$0")"
cc -O3 -fPIC -shared -mavx2 -fno-plt -pthread -Wall -Wextra -o bwdif_deint.so bwdif_deint.c
strip bwdif_deint.so 2>/dev/null || true
ls -l bwdif_deint.so
