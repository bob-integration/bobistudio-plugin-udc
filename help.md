# UDC — Convertisseur de format

Convertit un flux vidéo vers un format cible : résolution, cadence, chroma. Up/down/cross converter géométrique, moteur de calcul intégré (rééchantillonnage bilinéaire).

## Déployer et régler

Déployer depuis la palette **Traitements**. Le format de sortie se choisit dans le sélecteur de format (liste **Réglages → Vidéo**). Le format peut être changé **à chaud** depuis **Traitements → UDC**, qui offre aussi un interrupteur **Genlock** (sortie calée sur la grille PTP, activé par défaut ; désactivé = cadence libre).

## Format d'entrée

Transmis automatiquement au câblage depuis le producteur (résolution/chroma/cadence). Si absent, auto-détecté depuis la taille du flux.

## Insertion automatique

Sur la page **Câbles**, si une source et une destination ont des **formats incompatibles**, une fenêtre propose :
- Réutiliser la sortie d'un UDC existant (fan-out)
- Créer un UDC et l'insérer automatiquement
- Réutiliser un UDC libre
- Câbler quand même

## Conversions supportées

| Paramètre | Options |
|-----------|---------|
| Résolution | Libre (rééchantillonnage bilinéaire, ou « au plus proche » via le réglage `resample`) |

### Réglage `resample` (qualité / budget CPU)

- `bilinear` (défaut) : bilinéaire point fixe séparable, moteur numpy.
- `bilinear_fast` : **même bilinéaire** (sortie identique à l'octet près) via un noyau C fusionné embarqué — **×3 à ×4 plus rapide** (banc : 1080p→720p 169 fps, 720p→1080p 121 fps sur 1 cœur), recommandé quand le nœud est chargé et que la cible 50p n'est pas tenue. Si le noyau ne peut pas se charger (CPU sans AVX2, etc.), repli **automatique** sur `bilinear` — jamais d'échec ; le mode effectif est visible dans `GET /state` (`resample_effective`).
- `nearest` : « au plus proche », repli qualité minimal (~2 ms/trame).
| Cadence | 25, 50, et cadences fractionnaires exactes (23.976, 29.97, 59.94) — conversion par répétition/saut d'images |
| Chroma | 4:2:0, 4:2:2, 4:4:4 |
| Balayage | **progressif ↔ entrelacé**, dans les deux sens (voir ci-dessous) |

## Balayage : entrelacé en entrée ET en sortie

Le format de sortie porte un **balayage** (`scan`) et, s'il est entrelacé, un **ordre de champ**
(`field_order` : TFF/BFF). Choisir un format entrelacé dans le sélecteur (ex. « HD 1920×1080i50 »)
suffit : l'UDC écrit alors un vrai flux entrelacé — **1 grain = 1 champ**, à la cadence champ.

Les quatre conversions :

| Entrée → sortie | Ce que fait l'UDC |
|-----------------|-------------------|
| p → p | Rééchantillonnage d'image (historique). |
| i → p | **Désentrelacement**, au choix de l'opérateur — voir la section ci-dessous. |
| p → i | Chaque champ est prélevé **à son propre instant** : une source 1080p50 donne un **vrai** 1080i50 (2 instants par image, mouvement à 50 Hz), une source 1080p25 donne du PsF (les 2 champs viennent de la même image, sans peigne). |
| i → i | **Champ-natif de bout en bout** : chaque champ est rééchantillonné tel quel (c'est une image progressive de demi-hauteur). Aucun tissage, donc **aucune contamination entre champs** — et c'est aussi le chemin le moins cher. |

> **Règle** : on ne redimensionne **jamais** deux champs entrelacés comme une image pleine — cela
> mélangerait des lignes venant de deux instants différents (peigne étalé sur les lignes voisines).

Le **genlock** reste valable en entrelacé : la sortie est calée sur la grille PTP à la cadence
**image**, et les 2 champs d'une image portent les index `image×2` et `image×2+1` — la parité ne
peut donc pas s'inverser dans le temps.

## Désentrelacement (i → p)

Deux méthodes, réglables à chaud dans le panneau du convertisseur :

| Méthode | Ce qu'elle fait | Ce qu'on gagne | Ce qu'on perd |
|---------|-----------------|----------------|---------------|
| **Bob** *(défaut)* | Chaque **champ** devient une image entière (interpolation verticale, phase corrigée selon la parité). | **Aucun peigne, jamais.** Aucune latence ajoutée (un champ suffit). Le moins cher : **3,8 ms/image** en 1080i50 → 1080p (banc Xeon 6240R, noyau C). | La **moitié de la résolution verticale**, même sur une image **fixe** (une ligne sur deux est interpolée alors qu'elle existe dans l'autre champ) → mollesse et scintillement de ligne sur le détail fin. |
| **Tissage** | Les 2 champs sont recollés en une image. | Résolution verticale **intégrale** sur l'image fixe. | Sur du **mouvement**, le peigne de la source subsiste — et le rééchantillonnage vertical **l'étale** sur les lignes voisines. |

**Cadence de sortie** — elle découle du format de sortie choisi, et de rien d'autre :

- sortie **plus rapide que la trame source** (1080i50 → **50p**) : **une image par champ** → les
  50 instants par seconde de la source sont conservés (fluidité maximale) ;
- sortie **à la cadence trame** (1080i50 → **25p**) : **une image par trame** → moitié moins de
  charge ici **et en aval**, mais **on jette la moitié des instants** (un champ sur deux). La
  parité traitée est fixe (jamais alternée : cela ferait sauter la phase verticale d'½ ligne).

### Pourquoi pas bwdif ?

**Bwdif** décide **par pixel** : zone fixe → tissage (résolution verticale intégrale), zone en
mouvement → interpolation (aucun peigne). C'est le meilleur des deux mondes, au prix d'**un champ
de latence** (≈ 20 ms en 50i : il lui faut le champ suivant pour décider).

Il **n'est pas disponible** : son cœur, écrit en numpy pur (le moteur de l'UDC), a été **mesuré au
banc à 40,6 ms par champ** (Xeon 6240R, plans Y+Cb+Cr d'un champ 1080i, **hors** rééchantillonnage)
— contre un budget de **20 ms par champ** en 50p. Une variante allégée (sans détection sur le champ
précédent, interpolation linéaire) reste à 30,4 ms : le problème n'est pas l'algorithme, c'est
numpy (une dizaine de passes mémoire pleines par champ). Le rendre utilisable demande un **noyau C**
(comme `fused_resize.c`, qui a déjà fait ×3-4 sur le rééchantillonnage) : c'est un **chantier
séparé**, non engagé. En attendant, l'option est affichée **désactivée avec cette raison** plutôt
que repliée en silence sur autre chose.

## Mode tranche (latence réduite)

En conversion **à cadence identique** (entrée et sortie au même fps) d'une source progressive, l'UDC peut convertir et publier sa sortie **bande par bande** au fil de l'arrivée de la source (mode tranche MXL) : l'étage UDC n'ajoute alors plus ~1 image de latence de traversée.

- **Opt-in** : paramètre `slice_mode` au déploiement (désactivé par défaut — comportement historique strictement inchangé).
- Conversion de cadence (fps différents), source entrelacée **ou sortie entrelacée** → chemin classique (un grain entrelacé est un champ, pas une image à découper en bandes).
- Le rendu bandé est identique au rendu plein.

## Notes

- La conversion d'**espace colorimétrique** (BT.709/BT.2020, HDR/tone-mapping) est hors périmètre de l'UDC — elle fera l'objet d'un plugin dédié
- Les types qui adaptent eux-mêmes leur entrée (multiview, délai, encodeur…) ne déclenchent pas la proposition d'insertion UDC
