# Plan : azimut absolu des caméras, sans le soleil

Statut : proposition, à critiquer. Écrit sans avoir lu `labo/cam_calibration`.

## Ce qu'on a déjà

- `fetch_images.py` : balayage de 400°, une image tous les 10° environ.
- `estimate_fov.py` : FOV, distorsion et cap de chaque image **par rapport à la première**, en
  fermant le tour à 360°. Validé sur images synthétiques seulement.

## Ce qu'il manque

Par caméra, 3 angles : le décalage vers le nord, et l'inclinaison de l'axe de rotation (2 angles,
le mât n'est jamais parfaitement vertical). Avec la position et la hauteur de la caméra, on sait
alors projeter n'importe quel point de la carte dans l'image, et inversement.

Objectif proposé : erreur d'azimut inférieure à 1° (175 m à 10 km), mesurée sur des repères qui
n'ont pas servi au calcul.

## Étape 0 : valider l'existant sur St Péray

FOV mesuré sur chaque PTZ, paire d'images vérifiée à l'œil, deux balayages de la même caméra qui
donnent le même FOV et les mêmes caps. **On ne continue pas tant que ce n'est pas bon.**

## Étape 1 : repères cliqués (la vérité terrain)

1. Position de la caméra vérifiée sur orthophoto, à quelques mètres près, et hauteur.
2. Dans l'app : panorama à gauche, carte à droite. On clique le même objet des deux côtés
   (château d'eau, pylône, clocher, éolienne, sommet).
3. 1 repère donne le nord ; 3 ou plus, bien répartis sur le tour, donnent aussi l'inclinaison.
4. Un repère de plus est gardé pour contrôler le résultat.

Erreur due à la position : 10 m d'écart valent 0,57° à 1 km mais 0,11° à 5 km. Donc repères
lointains, au-delà de 3 km si possible.

## Étape 2 : relier les caméras d'un même mât

Les caméras d'un site voient le même paysage lointain. On apparie leurs balayages entre eux pour
obtenir leur décalage relatif : les repères d'une caméra servent à toutes, et un désaccord révèle
une erreur. Objets proches exclus (parallaxe).

## Étape 3 : ligne de crête automatique

1. Horizon théorique à 360° depuis la position de la caméra, calculé sur un modèle de terrain
   (IGN en France, Copernicus ailleurs), avec courbure terrestre et réfraction.
2. Horizon réel extrait du panorama (limite ciel / terre).
3. Recherche des 3 angles qui superposent les deux courbes.
4. Résultat accepté seulement si le meilleur calage est nettement devant le deuxième ; sinon
   retour à l'étape 1.

Comparé aux repères de l'étape 1 sur plusieurs sites avant de s'y fier. Points faibles : pays plat,
arbres proches, brume. Un modèle de surface (arbres et bâtiments compris) aide au premier plan.

## Étape 4 : azimut des poses de patrouille

Une image par pose, appariée au balayage : on obtient son azimut sans dépendre du moteur. Affichage
de l'écart avec l'azimut actuel. **Rien n'est écrit dans l'API sans validation humaine.** La même
mesure, refaite régulièrement, détecte une caméra qui a bougé.

## Pièges

- Nord géographique partout. Le nord de la grille Lambert 93 peut s'en écarter de plus de 2°.
- Nuages : ils bougent entre deux images et peuvent fausser les appariements.
- Une crête symétrique ou monotone peut donner un calage faux mais convaincant.

## Ordre proposé

0, puis 1 et 4 (utilisable en production), puis 2, puis 3. L'étape 3 fait gagner le plus de temps à
grande échelle, mais on ne peut pas la valider sans l'étape 1.

## Questions ouvertes

- Que fait déjà `labo/cam_calibration`, et avec quelle précision mesurée ?
- Quelle précision ont les coordonnées et hauteurs de nos stations ?
- Quelle erreur d'azimut est acceptable pour la localisation des fumées ?
