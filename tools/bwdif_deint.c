/* SPDX-License-Identifier: GPL-3.0-or-later
 * Copyright (C) 2026 BOBI SAS, France
 * Auteur : Cyril Mazouer, pour le compte de BOBI SAS.
 *
 * bwdif_deint.c — noyau C du DÉSENTRELACEUR ADAPTATIF « bwdif » pour l'UDC (i → p).
 *
 * Motivation (banc « fusion C/numba bat numpy 7-40× », cf. tools/fused_resize.c) : le bwdif est
 * un désentrelaceur w3fdif à 12 taps — lourd (FFmpeg le vectorise en assembleur). En numpy pur il
 * dépasse largement le budget de trame ; en C mono-thread ~28 ms/champ 1080i (Y+Cb+Cr) sur un
 * Xeon 6240R, encore au-dessus du budget 20 ms de 50p. Les LIGNES sont INDÉPENDANTES → le noyau
 * est PARALLÉLISÉ (pthreads, dépendance glibc uniquement — pas de libgomp) : N threads découpent
 * les lignes en bandes contiguës DISJOINTES → mise à l'échelle quasi linéaire (compute-bound, pas
 * memory-bound). Cible atteinte < 8 ms/champ avec ~5 cœurs physiques.
 *
 * ── Algorithme (variante bwdif à FENÊTRE 4 CHAMPS, latence +1 champ) ──────────────────────────
 * Désentrelace le CHAMP `cur` (parité p = lignes de trame 2k+p qu'il porte) en une TRAME
 * progressive pleine (2*fh lignes), à partir de 4 champs : nm2 (n−2), nm1 (n−1), cur (n),
 * np1 (n+1). Chaque champ est un demi-plan (fh lignes × w).
 *   • lignes GARDÉES (parité p, 2k+p) : COPIE du champ cur → résolution verticale INTÉGRALE ;
 *   • lignes INTERPOLÉES (parité 1−p, 2k+1−p) : décision PAR PIXEL adaptative au mouvement.
 * Pour une ligne interpolée (position temporelle k des champs de parité 1−p) :
 *   A=nm1[k], B=np1[k] (les DEUX vraies valeurs de cette ligne, instants n−1 et n+1) ;
 *   d=(A+B)>>1 (estimé temporel), td0=|A−B| (mouvement à cette ligne) ;
 *   c=cur[jc], e=cur[je] (lignes réelles au-dessus/en-dessous, jc=k−p, je=k+1−p) ;
 *   td1 via nm2 (mouvement des lignes gardées, passé) ; diff0=max(td0>>1, td1).
 *   ZONE FIXE (diff0=0) → sortie = d : les 2 vrais champs coïncident → ligne vraie reconstituée =
 *     tissage implicite → résolution verticale conservée, aucun peigne.
 *   ZONE EN MOUVEMENT → prédicteur SPATIAL bwdif (coef HF/LF si haute fréquence, sinon SP), borné
 *     par le garde-fou b/f/dc/de de yadif à [d−diff, d+diff] → pas de peigne.
 * Terme temporel FUTUR lointain (n+2) de FFmpeg VOLONTAIREMENT omis : il coûterait +1 champ de
 * latence supplémentaire ; on borne la fenêtre à n+1 → latence = +1 champ (déclarée dans /state).
 * Coefficients bwdif de Jim Easterbrook (BBC R&D), normalisés >>13, INDÉPENDANTS de la profondeur.
 *
 * ARITHMÉTIQUE ENTIÈRE STRICTEMENT IDENTIQUE au repli numpy de script.py (_bwdif_plane_np) :
 * décalages arithmétiques, mêmes min/max/abs, mêmes ordres → sortie OCTET-IDENTIQUE
 * (np.array_equal, cf. tools/equiv_bwdif.py). Locals en `int` (32 bits) : aucun débordement
 * (borne HF ~203·10^6 < 2^31 même en 12 bits). Le parallélisme ne change AUCUNE valeur (bandes de
 * lignes disjointes) → équivalence indépendante de nthreads.
 *
 * API (ctypes) : bwdif_plane_u8 / _u16. Renvoie 0 = OK.
 *   cur/nm1/np1/nm2 : 4 demi-plans (fh × w) contigus ;  dst : trame pleine (2*fh × w) contiguë
 *   parity : parité du champ cur (0 = lignes paires) ; clip_max : (1<<bit_depth)−1
 *   nthreads : nb de threads (≤0 → auto = min(cœurs de l'affinité, BWDIF_MAX_THREADS))
 * Thread-safety : aucune globale mutable ; un appel par plan (Y, Cb, Cr).
 *
 * Build : cc -O3 -fPIC -shared -mavx2 -fno-plt -pthread (voir tools/build_bwdif.sh). JAMAIS
 * -march=native (le .so est distribué et doit charger sur toute la flotte Xeon Scalable).
 */

#define _GNU_SOURCE
#include <stdint.h>
#include <string.h>
#include <pthread.h>
#include <sched.h>
#include <unistd.h>

#define BWDIF_ABI_VERSION 2
#define BWDIF_MAX_THREADS 12

int bwdif_abi_version(void) { return BWDIF_ABI_VERSION; }

/* Coefficients bwdif (Jim Easterbrook, BBC R&D) — identiques à libavfilter/bwdif.c. */
#define COEF_HF0 5570
#define COEF_HF1 3801
#define COEF_HF2 1016
#define COEF_LF0 4309
#define COEF_LF1 213
#define COEF_SP0 5077
#define COEF_SP1 981

#define BWABS(x)     ((x) < 0 ? -(x) : (x))
#define BWMIN(a, b)  ((a) < (b) ? (a) : (b))
#define BWMAX(a, b)  ((a) > (b) ? (a) : (b))
#define BWMIN3(a, b, c) BWMIN(BWMIN(a, b), c)
#define BWMAX3(a, b, c) BWMAX(BWMAX(a, b), c)

/* Traite la BANDE de lignes-champ [k0, k1) : lignes gardées + interpolées de cette bande. Les
 * bandes sont disjointes → aucun verrou, aucun faux partage significatif (lignes ≥ w octets). */
#define DEFINE_BWDIF_RANGE(NAME, PIX)                                                      \
static void NAME(const PIX *restrict cur, const PIX *restrict nm1,                          \
                 const PIX *restrict np1, const PIX *restrict nm2,                          \
                 int64_t fh, int64_t w, int p, int clip_max, PIX *restrict dst,             \
                 int64_t k0, int64_t k1)                                                    \
{                                                                                          \
    for (int64_t k = k0; k < k1; k++)   /* lignes GARDÉES : dst[2k+p] = cur[k] */          \
        memcpy(dst + (2 * k + p) * w, cur + k * w, (size_t)w * sizeof(PIX));                \
    for (int64_t k = k0; k < k1; k++) {   /* lignes INTERPOLÉES : dst[2k+(1-p)] */         \
        PIX *restrict drow = dst + (2 * k + (1 - p)) * w;                                   \
        const PIX *restrict A = nm1 + k * w, *restrict B = np1 + k * w;                     \
        const int64_t jc = k - p, je = k + 1 - p;                                           \
        if (jc < 0 || je >= fh) {   /* bord sans voisin spatial → temporel pur */           \
            for (int64_t j = 0; j < w; j++) drow[j] = (PIX)(((int)A[j] + B[j]) >> 1);       \
            continue;                                                                       \
        }                                                                                   \
        const PIX *restrict C = cur + jc * w, *restrict E = cur + je * w;                   \
        const PIX *restrict N2c = nm2 + jc * w, *restrict N2e = nm2 + je * w;               \
        const int spat = (k >= 1 && k + 1 < fh);                                            \
        const int full = (k >= 2 && k + 2 < fh);                                            \
        if (full) {   /* CAS COURANT : boucle colonne branchless (auto-vectorisée AVX2) */  \
            const PIX *restrict Am1 = nm1 + (k - 1) * w, *restrict Bm1 = np1 + (k - 1) * w; \
            const PIX *restrict Ap1 = nm1 + (k + 1) * w, *restrict Bp1 = np1 + (k + 1) * w; \
            const PIX *restrict Am2 = nm1 + (k - 2) * w, *restrict Bm2 = np1 + (k - 2) * w; \
            const PIX *restrict Ap2 = nm1 + (k + 2) * w, *restrict Bp2 = np1 + (k + 2) * w; \
            const PIX *restrict Cm = cur + (jc - 1) * w, *restrict Cp = cur + (je + 1) * w; \
            for (int64_t j = 0; j < w; j++) {                                               \
                int a = A[j], bb = B[j];                                                    \
                int d = (a + bb) >> 1, td0 = BWABS(a - bb);                                 \
                int c = C[j], e = E[j];                                                     \
                int td1 = (BWABS((int)N2c[j] - c) + BWABS((int)N2e[j] - e)) >> 1;           \
                int diff0 = BWMAX(td0 >> 1, td1);   /* diff temporel : zone fixe = 0 */     \
                int bv = (((int)Am1[j] + Bm1[j]) >> 1) - c;                                 \
                int fv = (((int)Ap1[j] + Bp1[j]) >> 1) - e;                                 \
                int dc = d - c, de = d - e;                                                 \
                int mmax = BWMAX3(de, dc, BWMIN(bv, fv));                                   \
                int mmin = BWMIN3(de, dc, BWMAX(bv, fv));                                   \
                int diff = BWMAX3(diff0, mmin, -mmax);                                      \
                int s2 = (int)Cm[j] + Cp[j];                                                \
                int hf = (COEF_HF0 * (a + bb)                                               \
                          - COEF_HF1 * ((int)Am1[j] + Bm1[j] + Ap1[j] + Bp1[j])            \
                          + COEF_HF2 * ((int)Am2[j] + Bm2[j] + Ap2[j] + Bp2[j])) >> 2;      \
                int iphf = (hf + COEF_LF0 * (c + e) - COEF_LF1 * s2) >> 13;                 \
                int ipsp = (COEF_SP0 * (c + e) - COEF_SP1 * s2) >> 13;                      \
                int interp = (BWABS(c - e) > td0) ? iphf : ipsp;                            \
                int hi = d + diff, lo = d - diff;                                           \
                interp = interp > hi ? hi : (interp < lo ? lo : interp);                    \
                interp = interp < 0 ? 0 : (interp > clip_max ? clip_max : interp);          \
                interp = (diff0 == 0) ? d : interp;   /* zone fixe → tissage (d) */         \
                drow[j] = (PIX)interp;                                                      \
            }                                                                               \
        } else {   /* lignes de bord (≤ 3 par côté) : prédicteur spatial simple (c+e)>>1 */ \
            const PIX *Am1 = spat ? nm1 + (k - 1) * w : (const PIX *)0;                     \
            const PIX *Bm1 = spat ? np1 + (k - 1) * w : (const PIX *)0;                     \
            const PIX *Ap1 = spat ? nm1 + (k + 1) * w : (const PIX *)0;                     \
            const PIX *Bp1 = spat ? np1 + (k + 1) * w : (const PIX *)0;                     \
            for (int64_t j = 0; j < w; j++) {                                               \
                int a = A[j], bb = B[j];                                                    \
                int d = (a + bb) >> 1, td0 = BWABS(a - bb);                                 \
                int c = C[j], e = E[j];                                                     \
                int td1 = (BWABS((int)N2c[j] - c) + BWABS((int)N2e[j] - e)) >> 1;           \
                int diff0 = BWMAX(td0 >> 1, td1);                                           \
                int diff = diff0;                                                           \
                if (spat) {                                                                 \
                    int bv = (((int)Am1[j] + Bm1[j]) >> 1) - c;                             \
                    int fv = (((int)Ap1[j] + Bp1[j]) >> 1) - e;                             \
                    int dc = d - c, de = d - e;                                             \
                    int mmax = BWMAX3(de, dc, BWMIN(bv, fv));                               \
                    int mmin = BWMIN3(de, dc, BWMAX(bv, fv));                               \
                    diff = BWMAX3(diff0, mmin, -mmax);                                      \
                }                                                                           \
                int interp = (c + e) >> 1;                                                  \
                int hi = d + diff, lo = d - diff;                                           \
                interp = interp > hi ? hi : (interp < lo ? lo : interp);                    \
                interp = interp < 0 ? 0 : (interp > clip_max ? clip_max : interp);          \
                interp = (diff0 == 0) ? d : interp;                                         \
                drow[j] = (PIX)interp;                                                      \
            }                                                                               \
        }                                                                                   \
    }                                                                                       \
}

DEFINE_BWDIF_RANGE(bwdif_range_u8,  uint8_t)
DEFINE_BWDIF_RANGE(bwdif_range_u16, uint16_t)

/* Nb de threads effectif : nthreads>0 imposé, sinon min(cœurs de l'affinité, MAX). */
static int bw_nthreads(int nthreads)
{
    if (nthreads > 0)
        return nthreads > BWDIF_MAX_THREADS ? BWDIF_MAX_THREADS : nthreads;
    int n = 0;
    cpu_set_t set;
    if (sched_getaffinity(0, sizeof(set), &set) == 0)
        n = CPU_COUNT(&set);
    if (n <= 0) {
        long online = sysconf(_SC_NPROCESSORS_ONLN);
        n = online > 0 ? (int)online : 1;
    }
    return n > BWDIF_MAX_THREADS ? BWDIF_MAX_THREADS : n;
}

/* Lanceur pthreads pour les deux profondeurs. Répartit [0, fh) en bandes contiguës DISJOINTES :
 * les threads 0..nt-2 en parallèle, la dernière bande sur le thread appelant, puis join. */
#define DEFINE_BWDIF_LAUNCH(NAME, PIX, RANGE)                                              \
typedef struct {                                                                           \
    const PIX *cur, *nm1, *np1, *nm2; int64_t fh, w; int p, clip_max;                        \
    PIX *dst; int64_t k0, k1;                                                               \
} NAME##_arg;                                                                               \
static void *NAME##_thread(void *v) {                                                       \
    NAME##_arg *a = (NAME##_arg *)v;                                                         \
    RANGE(a->cur, a->nm1, a->np1, a->nm2, a->fh, a->w, a->p, a->clip_max, a->dst,            \
          a->k0, a->k1);                                                                     \
    return (void *)0;                                                                        \
}                                                                                           \
int NAME(const PIX *cur, const PIX *nm1, const PIX *np1, const PIX *nm2,                    \
         int64_t fh, int64_t w, int parity, int clip_max, PIX *dst, int nthreads)          \
{                                                                                           \
    if (fh <= 0 || w <= 0) return -1;                                                        \
    const int p = parity & 1;                                                                \
    int nt = bw_nthreads(nthreads);                                                          \
    if ((int64_t)nt > fh) nt = (int)fh;                                                      \
    if (nt < 1) nt = 1;                                                                      \
    int64_t chunk = (fh + nt - 1) / nt;                                                      \
    pthread_t th[BWDIF_MAX_THREADS];                                                         \
    NAME##_arg args[BWDIF_MAX_THREADS];                                                      \
    int started = 0;                                                                         \
    for (int t = 0; t + 1 < nt; t++) {                                                       \
        int64_t k0 = (int64_t)t * chunk, k1 = k0 + chunk;                                    \
        if (k0 >= fh) break;                                                                 \
        if (k1 > fh) k1 = fh;                                                                \
        args[started] = (NAME##_arg){cur, nm1, np1, nm2, fh, w, p, clip_max, dst, k0, k1};   \
        if (pthread_create(&th[started], (void *)0, NAME##_thread, &args[started]) != 0)     \
            RANGE(cur, nm1, np1, nm2, fh, w, p, clip_max, dst, k0, k1);  /* repli inline */   \
        else                                                                                \
            started++;                                                                       \
    }                                                                                        \
    int64_t last0 = (int64_t)(nt - 1) * chunk;   /* dernière bande sur le thread appelant */  \
    if (last0 < fh)                                                                          \
        RANGE(cur, nm1, np1, nm2, fh, w, p, clip_max, dst, last0, fh);                       \
    for (int t = 0; t < started; t++)                                                        \
        pthread_join(th[t], (void *)0);                                                      \
    return 0;                                                                                \
}

DEFINE_BWDIF_LAUNCH(bwdif_plane_u8,  uint8_t,  bwdif_range_u8)
DEFINE_BWDIF_LAUNCH(bwdif_plane_u16, uint16_t, bwdif_range_u16)
