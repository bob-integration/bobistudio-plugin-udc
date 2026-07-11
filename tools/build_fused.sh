#!/bin/sh
# Build du noyau fusionné → tools/fused_resize.so (x86_64, glibc de la machine de build).
# À builder sur un hôte Debian trixie (= glibc 2.41 de l'image bobi-compute) ou plus ancien.
# -mavx2 : safe sur toute la flotte (Xeon Scalable Gen10/6240R) ; PAS de -march=native
# (le .so est distribué, il doit charger sur tous les nœuds).
set -e
cd "$(dirname "$0")"
cc -O3 -fPIC -shared -mavx2 -fno-plt -Wall -Wextra -o fused_resize.so fused_resize.c
ls -l fused_resize.so
