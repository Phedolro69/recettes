# Mes Recettes

Site de recettes personnel, simple et sans publicité.

- **Recettes** : photo, type (salade, plat, dessert…), badge végétarien / vegan ; filtres par temps, régime, ingrédients et site.
- **Menu** : propose X recettes pour demain, les prochains jours ou la semaine, avec « Changer » pour en tirer une autre.
- **Courses** : liste regroupée des ingrédients du menu, ajustée au nombre de personnes.

Le menu et la liste de courses sont gardés dans le navigateur (chaque appareil a les siens).

## Ajouter des recettes

Depuis le site, onglet **+ Ajouter** : collez des liens, puis validez le ticket GitHub qui s'ouvre.
Le robot (`scripts/importer.py`, lancé par `.github/workflows/site.yml`) lit chaque page, extrait la recette
(données schema.org JSON-LD, sinon microdonnées, sinon les listes « Ingrédients » / « Préparation »),
l'enregistre dans `recipes/` et republie le site. Une page qui liste des recettes est explorée : le robot suit ses liens.

## Corriger ou supprimer

Chaque recette est un fichier `recipes/<id>.json`. Modifiez-le ou supprimez-le sur GitHub : le site se reconstruit tout seul.

## En local

```
pip install -r scripts/requirements.txt
python scripts/importer.py https://exemple.fr/une-recette
python -m http.server   # puis http://localhost:8000
```

## Végétarien / vegan

Calculé par le robot à partir des ingrédients (`diet_of` dans `scripts/importer.py`). Pour forcer une valeur sur une recette,
ajoutez `"dietManual": "vegan"` (ou `"vegetarien"`, ou `""`) dans son fichier `recipes/<id>.json`.

## Parcourir un site entier

Donnez l'adresse d'accueil (ex. `https://freethepickle.fr/`) : le robot lit le plan du site (sitemap) et importe
chaque recette, 800 pages au maximum par passage. Relancer reprend là où il s'était arrêté.
