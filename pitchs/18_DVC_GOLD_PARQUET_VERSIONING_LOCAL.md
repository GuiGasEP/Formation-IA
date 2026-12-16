# Versionner un Gold Parquet avec DVC — atelier local

> **But.** Partir d'un `DataFrame` pandas, écrire `data/gold/gold.parquet`, conserver deux versions et revenir à la première. Tout se passe sur votre ordinateur. Les lignes ci-dessous sont **inventées** et leurs labels sont supposés déjà validés et mûrs ; l'atelier porte sur le versioning, pas sur la fabrication de vrais labels Indusense.

**Prérequis :** Git installé, Python **3.15** accessible sous le nom `python3.15`, un terminal et de l'espace disque pour deux versions. Les commandes sont données pour un shell macOS/Linux (`zsh` ou `bash`). On crée un **nouveau dossier d'exercice** : aucune commande n'initialise DVC dans le projet Indusense existant.

## 1. Comprendre qui garde quoi

| Élément | Rôle | Suivi par |
| --- | --- | --- |
| `data/gold/gold.parquet` | Les données Gold, avec leurs types ; fichier potentiellement volumineux. | **DVC**, dans son cache et dans notre réserve locale. |
| `data/gold/gold.parquet.dvc` | Petit fichier qui décrit la version du Parquet par une empreinte de contenu. | **Git**. |
| `.gitignore` et `.dvc/` | Règles d'exclusion et configuration DVC. | Git pour les fichiers de configuration pertinents ; le cache DVC reste ignoré. |
| `build_gold.py` et la petite source d'exercice | La recette et les quelques lignes qui permettent de refaire cet exemple. | Git. |
| `../dvc_gold_store/` | Une **réserve sur le disque local**, extérieure au dépôt et au cache DVC. DVC appelle cela un *remote*, même si aucun réseau n'est utilisé. | DVC avec `push` et `pull`. |

**En une phrase :** Git retient *quelle version des données va avec quelle version du code* ; DVC garde les octets des données. Parquet est un format de fichier adapté aux tables typées et compressées. DVC ne change pas le contenu du DataFrame et ne corrige pas sa qualité.

## 2. Installer la stack Python 3.15

Dans un terminal :

```bash
uv init atelier_dvc_gold
cd atelier_dvc_gold
git init -b main

uv python install 3.15
uv python pin 3.15
uv venv

uv add "pandas>=3.0.6,<4" "pyarrow>=26.0.1,<27" "dvc>=3,<4"
uv python -c "import sys, pandas, pyarrow, dvc; print(sys.version); print('pandas', pandas.__version__, 'pyarrow', pyarrow.__version__, 'dvc', dvc.__version__)"
dvc version
```

**Pourquoi ces trois bibliothèques ?** `pandas` crée le DataFrame ; `pyarrow` est le moteur qui écrit et relit le Parquet ; `dvc` versionne le fichier. Git est un programme système séparé. Pour un simple dossier local, installer **`dvc` sans extension de stockage** suffit : aucune dépendance cloud n'est nécessaire.

**Attention à Python 3.15.** pandas annonce sa compatibilité à partir de 3.0.6 ; PyArrow 26.0.1 publie des distributions Python 3.15 selon la plateforme. DVC annonce `Python >=3.9`, mais ses classificateurs publiés ne citent pas encore explicitement 3.15. Ce sont les commandes de vérification ci-dessus qui établissent si **votre environnement précis** fonctionne. Si `pip` échoue, conserver son message d'erreur, vérifier l'architecture et les versions disponibles ; ne pas contourner une incompatibilité en installant sans dépendances. Pour un cours reproductible, conserver ensuite les versions réellement obtenues dans un fichier de dépendances verrouillé.

Avant de créer des fichiers suivis, ignorer l'environnement virtuel :

```bash
printf '.venv/\n__pycache__/\n' > .gitignore
dvc init
```

`dvc init` crée le dossier `.dvc/` dans ce dépôt Git. On n'emploie pas `--no-scm` ici : **les versions seront nommées avec Git**.

## 3. Créer la petite source pédagogique

Dans la vraie chaîne Indusense, les features proviendront du Silver et les labels des événements validés. Ici, on crée trois lignes déjà préparées pour se concentrer sur l'export et le suivi.

```bash
mkdir -p data/source data/gold
cat > data/source/mesures_labelisees.csv <<'CSV'
prediction_id,machine_code,predicted_at,vibration_mean_6h,label
EX-001,M1,2026-05-10T08:00:00Z,2.0,0
EX-002,M2,2026-05-10T08:00:00Z,3.4,1
EX-003,M1,2026-05-11T08:00:00Z,2.8,0
CSV
```

Dans ce mini exemple, `vibration_mean_6h` est une **feature** supposée calculée uniquement sur les six heures précédant `predicted_at` ; `label` est la **classe** à prédire : `1` si panne confirmée dans l'horizon convenu, `0` si l'absence de panne a été vérifiée. Ces valeurs ont été inventées. Une ligne dont le label est encore inconnu ne devrait pas être forcée à `0` pour l'entraînement.

## 4. Passer du DataFrame au Parquet

Créer `build_gold.py` :

```python
from pathlib import Path

import pandas as pd

SOURCE = Path("data/source/mesures_labelisees.csv")
SORTIE = Path("data/gold/gold.parquet")

# read_csv retourne un DataFrame pandas.
gold = pd.read_csv(
    SOURCE,
    dtype={"prediction_id": "string", "machine_code": "string"},
)
gold["predicted_at"] = pd.to_datetime(gold["predicted_at"], utc=True)
gold["vibration_mean_6h"] = pd.to_numeric(gold["vibration_mean_6h"])
gold["label"] = gold["label"].astype("int8")

if gold["prediction_id"].duplicated().any():
    raise ValueError("prediction_id doit être unique")
if not set(gold["label"]).issubset({0, 1}):
    raise ValueError("Seuls les labels 0 et 1 validés sont attendus")

# Ordre stable pour que deux exécutions identiques produisent le même tableau.
gold = gold.sort_values(["predicted_at", "machine_code", "prediction_id"])
SORTIE.parent.mkdir(parents=True, exist_ok=True)
gold.to_parquet(SORTIE, engine="pyarrow", index=False)

# Vérification pédagogique : le fichier se relit et garde ses lignes/colonnes.
relu = pd.read_parquet(SORTIE, engine="pyarrow")
assert relu.shape == gold.shape
assert relu.columns.tolist() == gold.columns.tolist()
print(f"Gold écrit : {SORTIE} ({len(relu)} lignes)")
print(relu[["prediction_id", "label"]].to_string(index=False))
```

Exécuter depuis la racine de `atelier_dvc_gold` :

```bash
python build_gold.py
```

**`index=False`** évite d'ajouter l'index technique de pandas comme colonne Parquet. L'`engine="pyarrow"` rend explicite la bibliothèque utilisée. Le contrôle de relecture prouve que le fichier est lisible ; il ne prouve ni la qualité métier des labels ni l'absence de fuite temporelle. Dans le projet réel, ajouter le contrat Gold, les règles de disponibilité à l'instant de prédiction et les contrôles de qualité.

## 5. Enregistrer la version 1

Configurer une seconde copie des données **dans un dossier local à côté du dépôt**. La configuration de son chemin restera propre à cette machine :

```bash
mkdir -p ../dvc_gold_store
dvc remote add --local -d reserve_locale "$(cd ../dvc_gold_store && pwd)"
dvc add data/gold/gold.parquet
dvc push
git status --short
```

`dvc add` place le contenu dans le cache DVC, crée `data/gold/gold.parquet.dvc` et fait ignorer le Parquet par Git. `dvc push` copie la version dans `../dvc_gold_store/` ; il n'envoie rien sur Internet. Le mot `--local` concerne ici **l'emplacement de la configuration** (`.dvc/config.local`, ignoré par Git) ; la réserve est locale parce que son chemin est un dossier sur le disque.

Enregistrer dans Git le **petit pointeur** DVC, les règles d'exclusion, le code et la source de démonstration :

```bash
git add .dvc .gitignore build_gold.py data/source/mesures_labelisees.csv \
  data/gold/gold.parquet.dvc data/gold/.gitignore
git commit -m "Gold pédagogique version 1"
git tag gold-v1
git status --short
```

Le résultat attendu de `git status --short` est vide. Si Git demande de configurer `user.name` et `user.email`, utiliser votre identité Git habituelle, puis relancer le commit. **Ne pas faire** `git add -f data/gold/gold.parquet` : Git n'a pas vocation à stocker directement ce fichier.

## 6. Faire évoluer le Gold et enregistrer la version 2

Ajouter une nouvelle ligne fictive, puis reconstruire **le même chemin Parquet** :

```bash
printf '%s\n' 'EX-004,M3,2026-05-12T08:00:00Z,3.1,1' \
  >> data/source/mesures_labelisees.csv
python build_gold.py
dvc add data/gold/gold.parquet
dvc push
git add data/source/mesures_labelisees.csv data/gold/gold.parquet.dvc
git commit -m "Gold pédagogique version 2"
git tag gold-v2
```

On doit voir **3 lignes** en v1 et **4 lignes** en v2. Git mémorise l'évolution du CSV d'exemple et du pointeur `.dvc` ; DVC conserve les deux contenus Parquet distincts. `dvc add` est à refaire **à chaque modification** du fichier suivi, avant le commit Git.

## 7. Revenir à v1, puis à v2

```bash
git status --short
git switch --detach gold-v1
dvc checkout
python -c "import pandas as pd; print(len(pd.read_parquet('data/gold/gold.parquet')))"

git switch main
dvc checkout
python -c "import pandas as pd; print(len(pd.read_parquet('data/gold/gold.parquet')))"
```

**Résultat attendu :** `3`, puis `4`. `git switch` sélectionne le pointeur `.dvc` voulu ; `dvc checkout` remet le Parquet correspondant depuis le **cache local**. Le mode `--detach` permet de consulter l'ancien tag sans avancer la branche `main`.

Si le cache ne contient plus une ancienne version, `dvc checkout` ne peut pas la recréer seul. La réserve locale créée plus haut sert alors de source : après avoir sélectionné le tag, exécuter **`dvc pull`** au lieu de `dvc checkout`. Conserver cette réserve en dehors du dépôt ; Git et les fichiers `.dvc` seuls ne contiennent pas les octets Parquet. Une réserve sur **le même disque** ne protège pas d'une panne du disque : c'est une démonstration locale, pas une sauvegarde.

## 8. Ce qu'il faut retenir pour Indusense

1. **Créer un Gold canonique** à partir des données Silver et de labels réellement confirmés, avec un instant de prédiction, un horizon, une provenance et un schéma clairs. La maquette de cours utilise 24 h et une consolidation de 48 h ; vérifier le contrat réel.
2. **Écrire un Parquet** avec des types explicites, un ordre stable, une clé et des contrôles de lecture. Un DataFrame en mémoire n'est pas encore un artefact versionné.
3. **Versionner le fichier** avec `dvc add`, garder son `.dvc` dans Git, conserver les octets dans le cache et la réserve locale, et nommer les versions avec des commits/tags Git.
4. **Documenter ce que la version signifie** : dates couvertes, nombre de lignes et de labels par classe, origine des données, version du code et décision métier. Une empreinte DVC prouve une identité de contenu, pas que le dataset est correct.
5. **Ne pas écrire SMOTE dans le Gold canonique**. Les scalers, encodeurs et éventuels rééquilibrages s'ajustent uniquement sur les partitions d'entraînement du futur modèle ; le Gold versionné doit permettre de refaire un split honnête.

### Questions de vérification pour les stagiaires

- Quel fichier Git conserve-t-il pour retrouver un Parquet ? **`gold.parquet.dvc`.**
- Pourquoi `git switch gold-v1` ne suffit-il pas ? **Git change le pointeur ; DVC doit remettre les octets correspondants dans l'espace de travail.**
- Où se trouvent les anciennes versions si le cache est vidé ? **Dans la réserve locale, à condition d'avoir exécuté `dvc push` pour chaque version.**
- Si une ligne de panne a été corrigée, que faut-il faire ? **Recréer le Parquet, contrôler le contenu, refaire `dvc add` et `dvc push`, puis créer un nouveau commit ; conserver la raison de la correction.**

## Sources pour vérifier les commandes

- [DVC — démarrer et changer de version](https://doc.dvc.org/start) ; [DVC — `checkout`](https://doc.dvc.org/command-reference/checkout) ; [DVC — réserve locale](https://doc.dvc.org/user-guide/data-management/remote-storage).
- [pandas — `DataFrame.to_parquet`](https://pandas.pydata.org/docs/reference/api/pandas.DataFrame.to_parquet.html) ; [compatibilité Python 3.15 annoncée à partir de pandas 3.0.6](https://pandas.pydata.org/docs/whatsnew/v3.0.6.html).
- [PyArrow — installation](https://arrow.apache.org/docs/python/install.html) et [distributions PyArrow 26.0.1](https://pypi.org/project/pyarrow/26.0.1/) ; [DVC — paquet Python](https://pypi.org/project/dvc/).
