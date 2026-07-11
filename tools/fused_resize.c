/* SPDX-License-Identifier: GPL-3.0-or-later
 * Copyright (C) 2026 BOBI SAS, France
 *
 * fused_resize.c — noyau bilinéaire SÉPARABLE FUSIONNÉ pour l'UDC (chemin tranche).
 *
 * Motivation (banc « fusion C/numba bat numpy 7-40× ») : le chemin numpy fait 2 passes
 * PLEINES sur des tampons intermédiaires de la taille de la bande (gather lignes → produit
 * → gather colonnes → produit), soit ~6 lectures/écritures mémoire par échantillon. Ici les
 * deux passes sont FUSIONNÉES ligne par ligne : l'interpolation verticale écrit UNE ligne
 * temporaire (≤ 2×sw octets, résidente L1/L2), immédiatement consommée par la passe
 * horizontale qui écrit DIRECTEMENT la ligne de sortie. Trafic mémoire ≈ lecture des 2
 * lignes source + écriture de la ligne de sortie, point final.
 *
 * ARITHMÉTIQUE STRICTEMENT IDENTIQUE au chemin numpy point fixe de script.py :
 *   rows = (src[y0]·iwy + src[y1]·wy + ½) >> FRAC        (passe lignes)
 *   out  = (rows[x0]·iwx + rows[x1]·wx + ½) >> FRAC       (passe colonnes)
 * avec iw = 2^FRAC − w → sortie OCTET-IDENTIQUE (np.array_equal) au bilinéaire numpy,
 * y compris les passes sautées idy/idx (identité exacte). FRAC = 8 (8 bits) / 10 (10-12 bits).
 *
 * API (ctypes) : écrit les lignes de sortie [a, b) du plan redimensionné.
 *   src   : plan source (sh × sw), contigu ;  dst : plan de sortie (th × tw), contigu
 *   y0c/y1c/wy : mappings verticaux par ligne de sortie (taille th) — wy en point fixe
 *   x0c/x1c/wx : mappings horizontaux par colonne de sortie (taille tw)
 *   idy/idx    : 1 = grille inchangée sur l'axe → passe identité exacte (mappings ignorés)
 *   rowbuf     : tampon appelant de tw... non : de sw éléments uint32 (persistant, 1/worker)
 * Retour 0 = OK. Thread-safety : aucune globale ; un rowbuf PAR worker (comme _band_scratch).
 *
 * Build : cc -O3 -fPIC -shared (voir tools/build_fused.sh). Pas d'intrinsics : les boucles
 * sont écrites pour l'auto-vectorisation gcc (-mavx2 safe sur toute la flotte Xeon Scalable).
 */

#include <stdint.h>
#include <string.h>

#define FUSED_ABI_VERSION 1

int fused_abi_version(void) { return FUSED_ABI_VERSION; }

/* Une ligne de sortie : passe verticale (2 lignes source → rowbuf) puis horizontale
 * (rowbuf → dst). Macro générative pour les deux profondeurs (uint8 / uint16). */
#define DEFINE_FUSED(NAME, PIX)                                                     \
int NAME(const PIX *src, int64_t sh, int64_t sw,                                    \
         PIX *dst, int64_t th, int64_t tw,                                          \
         int64_t a, int64_t b,                                                      \
         const int32_t *y0c, const int32_t *y1c, const uint32_t *wy,                \
         const int32_t *x0c, const int32_t *x1c, const uint32_t *wx,                \
         int32_t frac, int32_t idy, int32_t idx, uint32_t *rowbuf)                  \
{                                                                                   \
    if (a < 0 || b > th || a > b) return -1;                                        \
    const uint32_t fone = (uint32_t)1 << frac, fhalf = fone >> 1;                   \
    for (int64_t i = a; i < b; i++) {                                               \
        PIX *out = dst + i * tw;                                                    \
        if (idy) {                          /* passe lignes = identité exacte */    \
            const PIX *r = src + i * sw;                                            \
            if (idx) { memcpy(out, r, (size_t)tw * sizeof(PIX)); continue; }        \
            const uint32_t iw0 = 0; (void)iw0;                                      \
            for (int64_t j = 0; j < tw; j++) {                                      \
                uint32_t v = (uint32_t)r[x0c[j]] * (fone - wx[j])                   \
                           + (uint32_t)r[x1c[j]] * wx[j];                           \
                out[j] = (PIX)((v + fhalf) >> frac);                                \
            }                                                                       \
            continue;                                                               \
        }                                                                           \
        const PIX *r0 = src + (int64_t)y0c[i] * sw;                                 \
        const PIX *r1 = src + (int64_t)y1c[i] * sw;                                 \
        const uint32_t w = wy[i], iw = fone - w;                                    \
        if (idx) {                          /* passe colonnes sautée : direct dst */\
            for (int64_t j = 0; j < tw; j++)                                        \
                out[j] = (PIX)(((uint32_t)r0[j] * iw + (uint32_t)r1[j] * w          \
                                + fhalf) >> frac);                                  \
            continue;                                                               \
        }                                                                           \
        /* FUSION : ligne v-interpolée dans rowbuf (L1/L2), consommée à chaud */    \
        for (int64_t j = 0; j < sw; j++)                                            \
            rowbuf[j] = ((uint32_t)r0[j] * iw + (uint32_t)r1[j] * w                 \
                         + fhalf) >> frac;                                          \
        for (int64_t j = 0; j < tw; j++) {                                          \
            uint32_t v = rowbuf[x0c[j]] * (fone - wx[j]) + rowbuf[x1c[j]] * wx[j];  \
            out[j] = (PIX)((v + fhalf) >> frac);                                    \
        }                                                                           \
    }                                                                               \
    return 0;                                                                       \
}

DEFINE_FUSED(fused_resize_u8,  uint8_t)
DEFINE_FUSED(fused_resize_u16, uint16_t)
