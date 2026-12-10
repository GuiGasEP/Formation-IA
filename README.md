<div align="center">

# 🏭 Indusense : couche Bronze

**Ingestion fidèle de données industrielles dans PostgreSQL, avec SQLAlchemy, Alembic et un notebook d'exploration.**

![Python](https://img.shields.io/badge/Python-3.15-3776AB?logo=python&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-4169E1?logo=postgresql&logoColor=white)
![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2.x-D71F00)
![Alembic](https://img.shields.io/badge/Alembic-migrations-6BA81E)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![uv](https://img.shields.io/badge/uv-gestionnaire-DE5FE9)

</div>

---

## 🎯 Le projet

Indusense fabrique des vis par **frappe à froid** sur un parc de 15 machines équipées de capteurs IoT (température, pression, tension, rotation, pièces produites, relevés toutes les heures). Un retard de livraison coûte cher : l'objectif à terme est de **prédire un arrêt non planifié dans les 48 h**.

Ce dépôt réalise la première étape d'une architecture en médaillon, la couche **Bronze** : charger les sources **sans rien déformer**, avec assez de traçabilité pour construire Silver puis Gold dessus.

```
 Sources                Bronze (ce dépôt)               Silver              Gold
 ───────                ─────────────────               ──────              ────
 telemetry.csv     ─┐
 releves_incidents ─┼─▶  PostgreSQL, schéma `bronze`  ─▶  typage, nettoyage ─▶  séries 48 h
 machine.sql       ─┘    valeurs en TEXT + traçabilité     dédoublonnage        cible de panne
```

## ✨ Ce que fait la couche Bronze

| Principe | Mise en œuvre |
| --- | --- |
| **Fidélité** | Chaque valeur source est conservée en `TEXT`, sans conversion. `NULL` SQL, `""`, `"0"`, `"001"` et `"NULL"` restent distincts. |
| **Types = hypothèses** | Pour chaque champ `x` : `x`, `x__orthogonal` (`int`, `float`, `bool`, `text`) et `x__semantic` (`IDENTIFIER`, `NUMBER`, `DATETIME`, `CATEGORIAL`, `FREE_TEXT`, `UNKNOWN`). Règles explicables, contrôlées sur **toutes** les valeurs. |
| **Traçabilité** | `batch_id` (UUID par exécution), `source_record_index`, `row_checksum` (SHA-256 des valeurs source), `completeness_ratio`. |
| **Rien n'est supprimé** | Pas de déduplication : rejouer une ingestion crée un **nouveau lot**. |
| **Erreurs explicites** | Insertion par paquets de 1 000, repli ligne à ligne par *savepoint*, journal JSONL, statut `SUCCEEDED` / `PARTIAL` / `FAILED`. |
| **Sûreté** | Le SQL source est **lu** avec `sqlglot`, jamais exécuté. Le schéma est géré **uniquement** par Alembic. |

### Tables produites

| Source | Table | Lignes |
| --- | --- | ---: |
| `datas/telemetry.csv` | `bronze.telemetry` | 135 626 |
| `datas/releves_incidents.csv` | `bronze.releves_incidents` | 1 245 |
| `datas/machine.sql.txt` (`INSERT INTO machine`) | `bronze.machine` | 15 |
| `datas/machine.sql.txt` (`INSERT INTO maintenance`) | `bronze.maintenance` | 115 |
| Une exécution | `bronze.ingestion_batch` | 1 par lot |

**Clé primaire** de chaque table : `(batch_id, source_record_index)`.

## 🚀 Démarrage rapide

**Prérequis :** [uv](https://docs.astral.sh/uv/), [Docker](https://www.docker.com/) et Python ≥ 3.15 (installé par `uv`).

```bash
# 1. Configuration locale (le fichier .env n'est jamais versionné)
cp .env.example .env            # puis adapter les mots de passe

# 2. Dépendances et services
uv sync
docker compose up -d            # PostgreSQL 17 + pgAdmin

# 3. Création du schéma (Alembic uniquement)
uv run --env-file .env alembic upgrade head

# 4. Ingestion, puis rapport
uv run --env-file .env python -m bronze.ingest
uv run --env-file .env python -m bronze.report

# 5. Notebook
uv run --env-file .env jupyter lab
```

Ouvrez ensuite [`Bronze.ipynb`](Bronze.ipynb) : il déroule tout l'atelier, avec les sorties.

| Service | Adresse | Connexion |
| --- | --- | --- |
| PostgreSQL | `localhost:5432` | `DATABASE_URL` du `.env` |
| pgAdmin | http://localhost:5050 | `PGADMIN_EMAIL` / `PGADMIN_PASSWORD` du `.env` |

> **pgAdmin :** pour enregistrer le serveur, utilisez l'hôte **`db`** (nom du service Docker), pas `localhost`. Les tables sont sous *Databases → indusense → Schemas → **bronze** → Tables*.

### Commandes `make`

Un [`Makefile`](Makefile) regroupe les commandes ci-dessus :

| Commande | Rôle |
| --- | --- |
| `make install` | installe les dépendances |
| `make db-up` / `db-down` / `db-status` | gère PostgreSQL |
| `make migrate` | applique les migrations |
| `make migration m="…"` | génère une migration (relecture humaine obligatoire) |
| `make bronze` | ingère les sources |
| `make bronze-check` | lit et valide les sources **sans écrire** |
| `make report` | rapport Markdown du dernier lot |
| `make notebook` | ouvre JupyterLab |

## 📓 Le notebook

[`Bronze.ipynb`](Bronze.ipynb) suit l'énoncé du TP ([`pitchs/sp1-tp1-bronze-pgsql.md`](pitchs/sp1-tp1-bronze-pgsql.md)) :

| § | Contenu |
| --- | --- |
| 1-2 | Connexion et inventaire des sources |
| 3-4 | Modèles SQLAlchemy, migration Alembic, Makefile |
| 5-6 | Inférence des types, empreinte SHA-256, complétude |
| 7 | Ingestion par lots, erreur volontaire, repli par savepoint |
| 8 | Rapport Markdown relu depuis la base |
| 9 | Contrôles de fidélité et critères de passage vers Silver |
| 10 | **Exploration visuelle** : 12 figures, indicateurs de qualité, points d'attention pour Silver |

## 🗂️ Structure du dépôt

```text
.
├── Bronze.ipynb              # notebook de l'atelier (exécuté)
├── bronze/
│   ├── contract.py           # fichiers, champs, volumes attendus, versions des règles
│   ├── sources.py            # lecture CSV en flux, extraction des INSERT (sqlglot)
│   ├── infer.py              # règles de typage, checksum, complétude
│   ├── models.py             # modèles SQLAlchemy du schéma bronze
│   ├── ingest.py             # ingestion par lots (CLI : --check)
│   ├── report.py             # rapport Markdown d'un lot
│   └── explore.py            # exploration visuelle en lecture seule
├── alembic/                  # migrations versionnées
├── datas/                    # sources (CSV et SQL)
├── pitchs/                   # contexte métier et énoncé du TP
├── docker-compose.yml        # PostgreSQL 17 + pgAdmin
├── Makefile
└── .env.example              # modèle de configuration
```

## 🔍 Quelques constats sur les données

Issus de la section 10 du notebook, ce sont des pistes pour Silver, pas des corrections appliquées :

- **1 346 quasi-doublons** `(machine, horodatage)`, **aucune copie exacte** : une règle de dédoublonnage est à définir.
- **2 828 relevés** avec au moins une mesure absente : valeur manquante explicite, **jamais 0 par défaut**.
- **Régime d'exploitation marqué** : ~58 pièces/h en journée, ~29 la nuit, ~14 le dimanche. Ce n'est pas une anomalie.
- **Cohérence entre sources** : toutes les références croisées (machines, incidents liés) sont valides.
- **Signal faible avant incident** : pression en moyenne légèrement plus basse dans les 48 h précédentes (piste pour Gold, sans test statistique).

## ⚠️ Points d'attention

- **Espaces de remplissage des CSV.** Les CSV sont alignés avec des espaces, et un champ vide est une suite d'espaces. La règle versionnée `csv-padding-strip-v1` les retire avant stockage, checksum et complétude ; sans elle, aucune cellule ne serait jamais « vide ».
- **Fichier SQL.** Il est fourni sous le nom `machine.sql.txt` ; le code accepte aussi `machine.sql`.
- **Plusieurs lots.** Chaque ingestion ajoute un lot. Pour repartir de zéro : `alembic downgrade base` puis `alembic upgrade head`.
- **Données personnelles.** `operator_name`, `operator_badge` et `comment` sont masqués dans les rapports et à pseudonymiser avant les couches aval.
- **Types inférés.** Les types `CATEGORIAL` et les indicateurs `bool` sont des hypothèses à faire confirmer par le métier.

## 📚 Références

[uv](https://docs.astral.sh/uv/guides/projects/) · [SQLAlchemy / PostgreSQL](https://docs.sqlalchemy.org/en/20/dialects/postgresql.html) · [Sessions et savepoints](https://docs.sqlalchemy.org/en/20/orm/session_transaction.html) · [Alembic](https://alembic.sqlalchemy.org/en/latest/tutorial.html) · [SQLGlot](https://sqlglot.com/)
