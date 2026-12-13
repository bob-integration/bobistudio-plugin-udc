# UDC — convertisseur de format de Bobi.Studio

*[English version](README.en.md)*

Convertisseur montant, descendant et croisé : adapte une entrée vidéo au format de sortie choisi.
Sous-module de [bobi.studio](https://github.com/bob-integration/bobistudio), monté sur `plugins/udc/`.

## Ce que ça fait

- **Résolution** libre, en bilinéaire ou au plus proche.
- **Cadence** : 25, 50 et cadences fractionnaires exactes (23,976, 29,97, 59,94), par répétition
  ou saut d'images.
- **Chroma** : 4:2:0, 4:2:2, 4:4:4.
- **Balayage** : progressif et entrelacé, en entrée comme en sortie. Deux champs ne sont jamais
  redimensionnés comme une image pleine.
- **Désentrelacement** au choix : bob (défaut, aucune latence), tissage, ou bwdif adaptatif au
  mouvement (noyau C, un champ de latence).
- **Genlock** : sortie calée sur la grille PTP, ou cadence libre.

Le format de sortie se change à chaud. La conversion d'espace colorimétrique n'est pas faite ici.

## Câblage

Sur la page Câbles, deux formats incompatibles déclenchent une proposition : insérer un UDC,
en réutiliser un, ou câbler quand même.

## Mode tranche

À cadence identique et en progressif, la sortie est publiée bande par bande, sans trame de
latence ajoutée. Réglage global : Réglages → MXL.

## Contrôle

Format, désentrelacement et genlock sont pilotables par les macros (`param_tree`). `GET /state`
rend la configuration effective ; `:8080` publie la cadence et les compteurs.

## Licence

GNU GPL v3 ou ultérieure — voir `LICENSE`.
