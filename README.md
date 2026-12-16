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

> **Bronze puis Silver :** ce dépôt contient la couche Bronze (ci-dessous) et la couche [Silver en 3FN](#-la-couche-silver-3fn-traçable-sans-imputation).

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
├── Bronze.ipynb              # notebook de l'atelier Bronze (exécuté)
├── Silver.ipynb              # notebook de l'atelier Silver (exécuté)
├── Gold.ipynb                # atelier DVC (partie I) puis construction du Gold (partie II, exécutée)
├── bronze/
│   ├── contract.py           # fichiers, champs, volumes attendus, versions des règles
│   ├── sources.py            # lecture CSV en flux, extraction des INSERT (sqlglot)
│   ├── infer.py              # règles de typage, checksum, complétude
│   ├── models.py             # modèles SQLAlchemy du schéma bronze
│   ├── ingest.py             # ingestion par lots (CLI : --check)
│   ├── report.py             # rapport Markdown d'un lot
│   └── explore.py            # exploration visuelle en lecture seule
├── silver/
│   ├── contract.py           # constantes, lecture de config/silver/rules.yml
│   ├── models.py             # modèles SQLAlchemy du schéma silver (3FN)
│   ├── rules.py              # conversions pures texte -> type (sans accès base)
│   ├── build.py              # lecture Bronze, transformation, chargement, bilan (CLI : --check)
│   └── impute.py             # temps B : estimations causales (dernière valeur connue antérieure)
├── gold/
│   ├── contract.py           # grain, horizon 48 h, consolidation, coupures, changelog, questions ouvertes
│   ├── build.py              # lecture seule du Silver, variables causales, label, partition, manifeste
│   ├── diagnostics.py        # ce que les données permettent d'apprendre (censure, signal, redondance)
│   ├── evaluation.py         # folds temporels et métriques par alerte
│   └── documentation.py      # dictionnaire des données et fiche du dataset
├── config/silver/rules.yml   # contrat des règles Silver (versionné)
├── alembic/                  # migrations versionnées
├── datas/                    # sources (CSV et SQL)
├── pitchs/                   # contexte métier et énoncé du TP
├── docker-compose.yml        # PostgreSQL 17 + pgAdmin
├── Makefile
└── .env.example              # modèle de configuration
```

## 🥈 La couche Silver (3FN, traçable, sans imputation)

Le notebook [`Silver.ipynb`](Silver.ipynb) suit l'énoncé [`pitchs/sp1-tp2-to_sliver.md`](pitchs/sp1-tp2-to_sliver.md) : temps A (structurer et qualifier), réponses du métier, puis temps B (imputer). Il appelle le package `silver/`, le même code que `make silver-build`.

| Principe | Mise en œuvre |
| --- | --- |
| **3FN motivée** | Dépendances fonctionnelles **testées sur les données** : `shift` (fonction de l'heure) et `action_type` (fonction du type) ne sont pas recopiés mais reconstitués par des vues, après confirmation du métier. `description` est **conservée** (saisie à la main). Le build refuse de charger si une seule ligne viole une dérivation. |
| **`batch_id` et hash suivent la ligne** | Une table `silver.<entité>_source` par entité : `(batch_id, source_record_index, row_checksum)` avec **clé étrangère réelle** vers le Bronze. Une ligne Silver issue de plusieurs lots a plusieurs sources. |
| **Tout est tracé** | `silver.transformation_log` (une ligne par règle : avant/après, lignes touchées, échecs, justification, validation métier), `silver.dedup_log`, `silver.missing_value`, `silver.quarantine`, `silver.value_override` (valeurs modifiées par décision métier). Règles versionnées dans [`config/silver/rules.yml`](config/silver/rules.yml) (`silver-rules-v2`). |
| **Déduplication** | Copies exactes (même `row_checksum`, ex. même fichier ingéré deux fois) : fusionnées et loguées. Même (machine, heure) mais valeurs différentes : on garde la **dernière ligne reçue**, dont les cellules vides sont complétées par la **dernière valeur non vide** (réponse métier Q1) ; chaque ligne remplacée est loguée (`ABSORBE_REMPLACE`) et reste liée à la ligne Silver, chaque cellule complétée est tracée dans `silver.value_override`. |
| **Temps** | Tous les instants sont en **UTC** (`TIMESTAMPTZ` : `observed_at`, `occurred_at`, `maintenance_at`), confirmé par le métier (Q2). |
| **Machine d'une intervention** | Celle de l'**incident**, qui fait foi (Q3) : 24 corrections tracées dans `silver.value_override`, cohérence garantie par une clé étrangère composite. |
| **Imputation (temps B)** | Un champ vide devient `NULL` **seulement en Silver**, expliqué dans le registre des manquants. Les absences de mesures (capteur défaillant, Q11) sont estimées par la **dernière valeur connue antérieure**, **sans plafond de durée** (Q15), dans une table **séparée** (`silver.measurement_estimate`) : strictement causale, avec source, âge et `was_missing`. Si la machine est **à l'arrêt** (en maintenance ou production à 0), la mesure est sans objet : elle n'est **pas estimée** et la raison est inscrite dans `silver.imputation_skip`. `silver.telemetry` n'est jamais écrasée. |
| **Confidentialité** | Opérateurs pseudonymisés (HMAC-SHA256, sel `SILVER_PSEUDONYM_SALT`) ; commentaire libre isolé dans `incident_comment`. Le badge est peu fiable (Q10) : jamais une clé. **Personne ne lit `silver.operator` ni `silver.incident_comment`** (Q14) : aucun privilège `PUBLIC` et sécurité au niveau des lignes forcée sans politique de lecture. Limite : un superutilisateur PostgreSQL (le compte `indusense` de `docker-compose`) la contourne ; en production, faire tourner le pipeline sous un rôle non superutilisateur. Les noms et commentaires en clair restent dans le Bronze. |

| Table / vue | Rôle |
| --- | --- |
| `machine`, `telemetry`, `incident`, `maintenance`, `operator`, `incident_comment` | entités 3FN typées |
| `ref_shift_hour`, `ref_shift`, `ref_maintenance_type` | valeurs dérivées (heure -> équipe, type -> action) |
| `machine_source`, `telemetry_source`, `incident_source`, `maintenance_source` | provenance Bronze |
| `run`, `run_batch` | manifeste d'une construction (lots lus, version des règles et du code, publication) |
| `measurement_estimate`, `imputation_decision`, `imputation_skip` | estimations du temps B, politique d'imputation, absences volontairement non estimées (avec la raison) |
| `v_incident`, `v_maintenance`, `v_telemetry_publiee`, `v_telemetry_completee`, `v_arret_non_planifie` | vues (équipe, type d'action, télémétrie publiée, **mesure observée sinon estimée** avec `*_was_missing` et `machine_a_l_arret`, **pannes = interventions réactives**) |

```bash
uv run --env-file .env alembic upgrade head   # schéma silver (4 migrations), Bronze intact
make silver-check                             # lit, vérifie, transforme en mémoire : n'écrit rien
make silver-build                             # construit le Silver puis applique le temps B (tous les lots SUCCEEDED ; --replace)
make silver-build batch=<UUID>,<UUID>         # ... ou depuis des lots choisis
make silver-impute                            # relance seulement le temps B sur le Silver courant
```

La variable `SILVER_PSEUDONYM_SALT` est obligatoire (voir [`.env.example`](.env.example)). Les artefacts d'une construction (manifeste, journaux, registres) sont écrits dans `artifacts/silver/<silver_run_id>/` (non versionné).

**Visuels :** l'exécution du notebook enregistre 15 figures dans `artifacts/silver/figures/` (non versionné) : schéma du modèle, bilan Bronze → Silver, doublons, une machine autour d'une panne, distributions, rythme de production, corrélations, incidents, maintenances, frise des événements, signal avant et après une panne (§11b), absences, imputation et pannes. Chaque figure est suivie, dans le notebook, de sa lecture (ce que l'on voit, ce que ça implique).

**Questions et réponses du métier :** [`pitchs/sp1-tp2-reponses-metier.md`](pitchs/sp1-tp2-reponses-metier.md) consigne chaque question, les réponses du 11 décembre, la décision appliquée et où la vérifier. Toutes les questions sont répondues et plus aucune règle n'attend de validation : la construction du Silver est `PUBLIE` (statut calculé à partir de `config/silver/rules.yml`). Les pannes (arrêts non planifiés) sont les interventions réactives, datées au début de l'incident lié (vue `silver.v_arret_non_planifie`).

## 🥇 La couche Gold (« panne dans les 48 h », versionnée avec DVC)

La partie II de [`Gold.ipynb`](Gold.ipynb) construit le Gold (version `48h-v2`) à partir du dernier run Silver `SUCCEEDED` et `PUBLIE`, avec le package `gold/`. Le Silver n'est jamais modifié. Chaque décision y est justifiée par une mesure faite dans le notebook.

| Principe | Mise en œuvre et **pourquoi** |
| --- | --- |
| **Grain et cible** | Une ligne = une machine × une heure UTC. `label = 1` si un arrêt non planifié (`debut_arret`, `silver.v_arret_non_planifie`) débute dans ]t ; t + 48 h]. |
| **Consolidation de 103 jours** | Le délai incident → intervention va de 1,7 à 102,7 jours et croît avec le temps : un arrêt récent n'est pas encore connu. Avec 0 h (v1), la fin de l'historique recevait de **faux labels 0**. `load_silver` refuse de construire si ce délai dépasse la consolidation. |
| **Labels pas mûrs** | Fenêtre + consolidation dépassant la fin de l'historique (28 % des lignes) : fichier **à part** (`gold_non_mur.parquet`, label `NULL`), jamais forcé à 0. |
| **Partition `en_panne`** | De `debut_arret` à la fin de l'intervention (49 jours en moyenne, 19 % des lignes) : pas d'alerte voulue sur une machine déjà déclarée en panne, et `0` n'y veut dire que « pas de nouvelle panne ». Réversible (colonne `panne_en_cours`). La télémétrie n'y diffère pas de façon mesurable : ce n'est **pas** l'argument. |
| **Variables causales (135)** | Télémétrie à t, fenêtres passées 6/24/48 h, delta et pente 24 h, **z-scores par machine** (référence 30 jours arrêtée 48 h avant t), incidents passés (tous), historique de maintenance, **usure**, attributs machine, indicateurs de qualité. Preuve : recalcul sur un Silver **tronqué** (télémétrie, incidents, maintenances et arrêts connus à t₀) + recalculs indépendants. |
| **Exclusions** | Nom, badge, identifiant de l'opérateur, `shift`, commentaires, identifiants de traçabilité : jamais lus. Aucune variable d'heure ou de jour (elle reconstruirait l'équipe). `machine_code`, `prediction_id`, `episode_id`, `panne_en_cours`, `partition` ne sont jamais des variables. |
| **Découpage** | `train` (12,7 pannes) / `val` (4) / `test` (4), coupures 2025-10-01 et 2026-01-01, zones `purge` de 48 h avant chaque coupure. `episode_id` permet une validation croisée par épisode. |
| **Jeu réduit** | 121 variables sur 135 (|corr| ≤ 0,95, train, **sans le label**) déclaré dans le manifeste. |
| **Évaluation** | `gold.evaluation` : folds temporels extensibles et métriques **par alerte** (pannes détectées, avance, fausses alertes par mois). L'exactitude est trompeuse (~1 % de positifs). |
| **Documentation** | Avec chaque version, dans le dépôt isolé : `GOLD_CARD.md` (fiche), `gold_dictionary.csv` (une ligne par colonne : rôle, description, pourquoi), `gold_manifest.json` (partitions, constats, limites, questions ouvertes, changelog). |
| **Versionnement** | Dépôt Git + DVC **isolé** `artifacts/gold_dvc/indusense_gold/` (non versionné ici) : pointeurs `.dvc`, documents et instantané de la recette dans Git, octets dans le cache et la réserve locale `artifacts/gold_dvc/gold_store/`. Tags `gold-48h-v1` et `gold-48h-v2`. DVC n'est **pas** initialisé dans ce projet. |

**Limites à garder en tête :** 25 arrêts seulement ; aucun signe avant-coureur net de la télémétrie avant `debut_arret` (moyennes sur 24 h) ; le meilleur pouvoir de séparation vient de l'historique de maintenance, **à comprendre avec le métier** ; les lignes positives voisines ne sont pas indépendantes. Les questions ouvertes sont listées dans la fiche.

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
