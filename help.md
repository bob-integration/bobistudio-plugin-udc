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

## Mode tranche (latence réduite)

En conversion **à cadence identique** (entrée et sortie au même fps) d'une source progressive, l'UDC peut convertir et publier sa sortie **bande par bande** au fil de l'arrivée de la source (mode tranche MXL) : l'étage UDC n'ajoute alors plus ~1 image de latence de traversée.

- **Opt-in** : paramètre `slice_mode` au déploiement (désactivé par défaut — comportement historique strictement inchangé).
- Conversion de cadence (fps différents) ou source entrelacée → chemin classique.
- Le rendu bandé est identique au rendu plein.

## Notes

- La conversion d'**espace colorimétrique** (BT.709/BT.2020, HDR/tone-mapping) est hors périmètre de l'UDC — elle fera l'objet d'un plugin dédié
- Les types qui adaptent eux-mêmes leur entrée (multiview, délai, encodeur…) ne déclenchent pas la proposition d'insertion UDC
