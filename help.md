# UDC — Convertisseur de format

Convertit un shm vidéo vers un format cible (résolution, cadence, chroma, colorimétrie). Up/down/cross converter basé sur ffmpeg.

## Déployer et régler

Déployer depuis la palette **Traitements**. Le format de sortie se choisit dans le sélecteur de format (liste **Réglages → Vidéo**). Le format peut être changé **à chaud** depuis **Traitements → UDC**.

## Format d'entrée

Transmis automatiquement au câblage depuis le producteur (résolution/chroma/cadence). Si absent, auto-détecté depuis la taille du shm.

## Insertion automatique

Sur la page **Câbles**, si une source et une destination ont des **formats incompatibles**, une fenêtre propose :
- Réutiliser la sortie d'un UDC existant (fan-out)
- Créer un UDC et l'insérer automatiquement
- Réutiliser un UDC libre
- Câbler quand même

## Conversions supportées

| Paramètre | Options |
|-----------|---------|
| Résolution | Toute résolution ffmpeg (scale) |
| Cadence | 25, 29.97, 50, 59.94, etc. |
| Chroma | 4:2:0, 4:2:2, 4:4:4 |
| Colorimétrie | BT.709, BT.2020, PQ, HLG, BT.601 |

## Notes

- Le HDR/tone-mapping n'est pas géré (les flags de colorimétrie sont posés mais pas convertis)
- Les types qui adaptent eux-mêmes leur entrée (multiview, délai, encodeur, sender) ne déclenchent pas la proposition UDC
