# Atelier Indusense — construire le Silver en 3FN, qualifier les données, puis décider des imputations

> **Public :** stagiaires ML Engineer. **Prérequis :** Bronze chargé dans PostgreSQL selon [l'atelier précédent](21_bronze_ingestion_postgresql_llm.md), Python 3.13+, `uv`, SQLAlchemy, Alembic et pgAdmin. **But :** produire un Silver traçable et utilisable sans faire disparaître les questions métier. Le modèle proposé est volontairement simple : les stagiaires doivent le compléter et motiver leurs choix.

## 0. Le contrat de départ et les deux temps de l'atelier

Le Bronze contient quatre tables sources et un registre d'ingestion. Chaque valeur source y est conservée en texte ; les types inférés, le `batch_id`, la position source, le checksum et la complétude accompagnent les lignes. On choisit explicitement les `batch_id` à lire et on vérifie leur statut avant de commencer : un lot `PARTIAL` demande une décision, il ne devient pas automatiquement un Silver complet.

| Temps | Question | Résultat |
| --- | --- | --- |
| **A. Structurer et qualifier** | « Que savons-nous, qu'avons-nous transformé, quels cas sont discutables ? » | Modèle relationnel 3FN, champs typés, journal de transformations, décisions sur les doublons, boxplots, registres des valeurs manquantes et atypiques. |
| **B. Décider d'une estimation** | « Pour quels usages une valeur absente peut-elle être estimée, avec quelles informations ? » | Politique d'imputation motivée, exemples Indusense, éventuelles valeurs estimées séparées des mesures et validation avant Gold. |

**Arrêt pédagogique entre A et B :** rendre tous les artefacts du temps A avant de remplacer le moindre `NULL`. Un Silver peut parfaitement contenir des mesures absentes, expliquées et exploitables selon les usages.

## 1. Comprendre la 3FN sur un exemple de machines

La **troisième forme normale (3FN)** consiste ici à ranger les faits selon l'objet qu'ils décrivent. Une mesure décrit une observation ; le modèle et la ligne de production décrivent une machine. Une intervention ou un incident décrivent un événement distinct. Une table unique qui répéterait `model`, `production_line` et `location` sur chaque mesure multiplierait les copies et rendrait une correction difficile.

| Table Silver | Clé et relation | Quelques colonnes | Ce qu'elle représente |
| --- | --- | --- | --- |
| `silver.machine` | `machine_code` unique | `model`, `production_line`, `location`, `criticality`, capacités | Une machine du référentiel ; `machine_code` vient de `bronze.machine`. |
| `silver.telemetry` | `telemetry_id` ; FK `machine_code` → `machine` | `observed_at_local`, `temperature_c`, `pressure_bar`, `voltage_mean_v`, `rotation_mean_rpm`, `pieces_produced` | Une observation typée. Le `machine_id` de la source est **rapproché** du `machine_code` du référentiel après contrôle. |
| `silver.incident` | `incident_id` ; FK `machine_code` → `machine` | date/heure, `severity`, `shift`, drapeaux `type_*` | Un incident rapporté. Sa gravité et ses drapeaux ne constituent pas automatiquement une « panne non planifiée ». |
| `silver.maintenance` | `maintenance_id` ; FK `machine_code` → `machine` | `maintenance_at`, `maintenance_type`, `duration_hours`, `related_incident_id` | Une intervention. Le lien vers un incident est facultatif et doit être vérifié avant de poser une FK. |
| `silver.telemetry_source` | FK `telemetry_id` ; couple `(batch_id, source_record_index)` unique pour cette source | `row_checksum` | Lien entre chaque observation Silver et sa ou ses lignes Bronze. Une éventuelle consolidation conserve **toutes** ses sources. |

La clé `telemetry_id` est technique. **Ne pas** poser d'emblée `UNIQUE(machine_code, observed_at_local)` : ce couple se répète effectivement dans la source et le métier doit dire s'il s'agit de mesures distinctes, de réémissions ou de copies. Une table de décisions peut ensuite justifier la règle de consolidation. Pour les autres tables, prévoir aussi un lien vers leurs lignes Bronze, même si l'exemple ci-dessous détaille seulement la télémétrie.

**Exercice 3FN, deux minutes.** Où placer `model` si une machine a 8 000 mesures ? Dans `silver.machine`, une fois par machine. Où placer `temperature_c` ? Dans `silver.telemetry`, pour chaque observation. Si l'identité de l'opérateur doit être utile, vérifier la dépendance `operator_badge → operator_name` puis envisager une table opérateur distincte avec accès restreint ; pour l'analyse Silver, éviter de recopier nom, badge et commentaire libre sans besoin démontré.

### Un modèle SQLAlchemy minimal à étendre

Les quatre modèles source du Bronze **ne changent pas**. Ajouter des modèles Silver dans `silver/models.py` et les importer dans le `Base.metadata` commun. Cet extrait montre la relation machine → télémétrie et les types ; il ne prétend pas résoudre les doublons ou le fuseau horaire.

```python
from datetime import datetime
from decimal import Decimal
from sqlalchemy import DateTime, ForeignKey, Identity, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column
from bronze.models import Base

class Machine(Base):
    __tablename__ = "machine"
    __table_args__ = {"schema": "silver"}
    machine_code: Mapped[str] = mapped_column(String(16), primary_key=True)
    model: Mapped[str | None] = mapped_column(String(32))
    production_line: Mapped[str | None] = mapped_column(String(16))
    location: Mapped[str | None] = mapped_column(String(16))
    criticality: Mapped[str | None] = mapped_column(String(8))
    # À étendre : capacités, date de mise en service, règles de nullabilité.

class Telemetry(Base):
    __tablename__ = "telemetry"
    __table_args__ = {"schema": "silver"}
    telemetry_id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    machine_code: Mapped[str] = mapped_column(
        String(16), ForeignKey("silver.machine.machine_code"), nullable=False
    )
    observed_at_local: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    temperature_c: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    pressure_bar: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    # À étendre : tension, rotation, pièces produites, état de qualité.
```

`telemetry.csv` porte des dates comme `2025-06-01 00:00:00` **sans fuseau explicite**. Le modèle les nomme `observed_at_local` et ne leur attribue pas arbitrairement UTC. Le rapprochement temporel avec `maintenance_at`, qui contient un décalage explicite, attend une règle métier de fuseau. Si cette règle est établie, une migration et une transformation versionnée pourront produire un instant UTC.

**Prompt 1 à confier au LLM — modèle et dépendances fonctionnelles :**

> À partir de `bronze.machine`, `bronze.telemetry`, `bronze.releves_incidents` et `bronze.maintenance`, propose un modèle Silver en 3FN. Commence par `Machine` et `Telemetry`, puis complète `Incident`, `Maintenance` et les tables de traçabilité. Pour chaque table, donne la granularité d'une ligne, la clé primaire, les clés étrangères, les attributs qui en dépendent et les règles qui restent à faire confirmer. `machine_id` dans la télémétrie correspond possiblement à `machine_code` dans le référentiel : vérifie les valeurs avant toute FK. N'invente ni fuseau ni unicité machine-heure. Garde des liens vers `(batch_id, source_record_index, row_checksum)` du Bronze ; une ligne Silver consolidée peut avoir plusieurs sources. Produis des modèles SQLAlchemy 2.x typés et une migration Alembic à relire avant application. N'écris aucune imputation.

### Migration : ajouter Silver sans toucher à Bronze

Créer `silver/__init__.py`, importer les modèles Silver dans `alembic/env.py` et étendre le filtre `include_name` de l'atelier Bronze. Il doit inclure **les deux schémas** `bronze` et `silver` ; sinon l'autogénération ne voit pas correctement le Silver. Exemple de principe :

```python
SCHEMAS = {"bronze", "silver"}

def include_name(name, type_, parent_names):
    if type_ == "schema":
        return name in (None, *SCHEMAS)
    if type_ == "table":
        schema = parent_names["schema_name"]
        return schema in SCHEMAS and f"{schema}.{name}" in target_metadata.tables
    return True
```

Créer d'abord le schéma `silver` dans la migration (`op.execute("CREATE SCHEMA IF NOT EXISTS silver")`), puis les tables et leurs FK. Si le schéma n'existe pas encore, une migration **manuelle** initiale est le choix le plus lisible. Pour les modifications suivantes, `make migration m="..."`, relire le fichier produit, puis `make migrate`. Vérifier dans pgAdmin que les tables Bronze et leurs volumes n'ont pas changé. Les contraintes d'unicité métier ne sont ajoutées qu'après la décision de déduplication.

## 2. Écrire le registre des transformations avant de convertir

Trois mots souvent confondus :

| Mot | Ici, en Silver | Exemple |
| --- | --- | --- |
| **Normalisation relationnelle** | Organiser les tables en 3FN. | `model` dans `machine`, pas répété sur `telemetry`. |
| **Normalisation / standardisation des valeurs** | Unifier les écritures et les unités **selon des règles explicites**. | `" high " → "HIGH"` pour `criticality`, si c'est bien le même code. |
| **Mise à l'échelle pour le ML** | Ajuster un `StandardScaler`, `MinMaxScaler`, etc. | À réserver au pipeline Gold/modèle, après le découpage temporel du train ; ce n'est pas le nettoyage Silver. |

Créer `config/silver/rules.yml` (ou un document équivalent) et un journal de transformations. Pour chaque règle : identifiant/version, source, colonne cible, condition, avant/après, nombre de lignes touchées, échecs, justification et validation métier. **Ne pas piloter le pipeline avec un prompt libre au moment de l'exécution** : le LLM aide à écrire des règles déterministes, que l'on versionne et teste ensuite.

| Ordre | Exemple issu des sources | Décision et preuve attendue |
| --- | --- | --- |
| 1. Type et absence | `temperature_c` en texte, `""` présent dans le CSV | `Decimal` ou `NUMERIC` si convertible ; `""` devient `NULL` Silver et reste accessible dans Bronze. Journaliser les échecs. |
| 2. Temps | `date` + `time` de l'incident ; `timestamp` de télémétrie | Fusionner uniquement les deux champs de l'incident selon leur format ; conserver la provenance ; documenter le fuseau **avant** de les comparer à `maintenance_at`. |
| 3. Identifiants | `machine_id` CSV / `machine_code` SQL | Contrôler la correspondance et les valeurs orphelines ; créer la FK après validation. |
| 4. Catégories | `criticality`, `maintenance_type`, `shift` | Supprimer les espaces et harmoniser la casse si la nomenclature le permet ; garder une table de correspondance des anciens/nouveaux codes. |
| 5. Unités et bornes | °C, bar, V, tr/min ; durée en heures | Confirmer les unités et les domaines physiques avec le métier ; signaler les valeurs impossibles sans effacer les pics rares. |
| 6. Confidentialité | `operator_name`, `operator_badge`, `comment` | Prévoir accès restreint et données minimales dans Silver ; ne pas exposer les textes personnels dans les exemples ou graphiques. |

**Prompt 2 au LLM — règles exécutables :**

> Produis un contrat `config/silver/rules.yml` à partir des quatre tables Bronze, puis des fonctions Python pures pour convertir les textes et journaliser les échecs par source, lot et position. Commence par `machine_code`, `observed_at_local`, `temperature_c`, `pressure_bar`. Ne convertis pas un identifiant en nombre ; ne transforme pas `"NA"` ou `"0"` en absence sans règle validée. Une conversion impossible crée un cas à examiner, avec la valeur Bronze et son motif ; ne la remplace pas par zéro. Montre un avant/après et les assertions qui prouvent que `"46.348"` devient une mesure numérique et qu'une chaîne vide devient `NULL` seulement dans Silver.

## 3. Déduplication : une décision métier, pas une commande automatique

Sur **le fichier de référence**, 135 626 lignes de télémétrie correspondent à 134 280 couples distincts `(machine_id, timestamp)`. Il existe **1 340 groupes** ayant plusieurs lignes (1 334 doubles, 6 triples), soit **1 346 lignes supplémentaires** par rapport à une ligne par couple. Le premier couple répété présente deux mesures de température différentes (`46.348` et `46.332`). Avec la règle `json-values-v1`, aucune ligne du fichier n'est une copie strictement identique d'une autre. Ces chiffres décrivent le **fichier** ; les comptages du Bronze peuvent changer si plusieurs lots sont chargés.

| Ce qu'on observe | Exemple | Question au métier | Décision possible |
| --- | --- | --- | --- |
| Même checksum et mêmes valeurs, y compris entre lots | même CSV réingéré | Une seule observation source a-t-elle été livrée deux fois ? | N'en garder qu'une représentation analytique ; inscrire **toutes** les lignes Bronze dans le registre de copies. |
| Même machine et heure, valeurs différentes | `MACH-01`, `00:00`, `46.348` et `46.332` °C | Deux capteurs, deux acquisitions, réémission corrigée, ou agrégation horaire ? | Conserver les deux en attente ; si une moyenne est validée, calculer une seule valeur avec effectif et provenance complète. |
| Même `incident_id`, descriptions ou statuts différents | signalement modifié | Le second enregistrement corrige-t-il le premier ? Comment l'identifier ? | Résoudre selon la règle de version confirmée ou garder le conflit en revue. |
| Même `maintenance_id` | intervention répétée dans deux lots | Réingestion ou mise à jour réelle ? | Comparer les champs et la chronologie de la source avant de remplacer quoi que ce soit. |

**Pas de `drop_duplicates(subset=["machine_id", "timestamp"])` ni de « garder le dernier » sans justification.** Le checksum porte sur les valeurs source, pas sur l'identité d'un événement métier ; confronter les colonnes et le périmètre du hash. Prévoir un registre `copies_exactes`, un registre `conflits` et une décision `retenu / consolidé / en attente / exclu pour usage précis`. Dans `silver.telemetry_source`, toutes les lignes ayant contribué à une consolidation pointent vers le même `telemetry_id`. Les lignes en attente restent traçables même si elles ne sont pas publiées dans la vue analytique.

**Prompt 3 au LLM — analyse avant déduplication :**

> Écris une cellule qui groupe la télémétrie Bronze par `(machine_id, timestamp)` et, séparément, par `row_checksum` vérifié avec les valeurs d'origine. Affiche groupes simples/doubles/triples, exemples de groupes divergents, comparaison dans et entre les `batch_id`. N'élimine aucune ligne. Produis un registre CSV avec `batch_id`, `source_record_index`, clé candidate, checksum, statut provisoire et question métier, sans exposer de données personnelles d'incident. Ajoute une fonction de consolidation **désactivée par défaut** qui ne s'applique qu'après validation d'une règle nommée et versionnée.

## 4. Voir les valeurs atypiques : boxplots, puis retour au temps

Un **boxplot** montre la médiane, les quartiles et les points éloignés de la distribution. Un point éloigné est un **candidat à examiner** : une température élevée peut annoncer la panne que nous voulons prédire. Comparer des machines de même modèle ou régime ; une distribution globale peut mélanger plusieurs situations.

Ajouter la dépendance graphique et construire une cellule depuis la table Silver **déjà typée** :

```bash
uv add matplotlib
```

```python
import os
import pandas as pd
import matplotlib.pyplot as plt
from sqlalchemy import create_engine, text

engine = create_engine(os.environ["DATABASE_URL"])
sql = text("""
    SELECT t.machine_code, t.observed_at_local, m.model,
           t.temperature_c, t.pressure_bar, t.rotation_mean_rpm
    FROM silver.telemetry AS t
    JOIN silver.machine AS m USING (machine_code)
""")
with engine.connect() as conn:
    donnees = pd.read_sql(sql, conn)

fig, ax = plt.subplots(figsize=(9, 4))
donnees.boxplot(column="temperature_c", by="model", ax=ax)
fig.suptitle("")
ax.set(title="Température par modèle", xlabel="Modèle", ylabel="°C")
fig.tight_layout()
plt.show()
```

Reproduire séparément pour `pressure_bar` et `rotation_mean_rpm` : les unités diffèrent, les mettre sur le même axe serait trompeur. Pour chaque point signalé, revenir à sa machine, à son horodatage et à une courbe des **48 h précédentes**, puis à la ligne Bronze. Documenter `suspect_statistique`, `impossible_selon_regle_metier`, `plausible_a_conserver`, `en_attente`. Le boxplot ne supprime, n'écrête et n'impute aucune valeur.

**Prompt 4 au LLM — visualisation et registre :**

> Produis un boxplot par modèle pour température, pression et rotation, un graphique par variable et avec effectifs visibles. Pour les candidats éloignés (règle IQR de visualisation, versionnée), génère un registre avec `telemetry_id`, machine, date, variable, valeur, bornes du groupe et statut `à examiner`. Ajoute une courbe des 48 h **passées** pour un cas choisi. Ne supprime aucune observation sur la seule base du boxplot ; distingue valeur impossible selon une règle validée et pic rare potentiellement annonciateur de panne.

## 5. Isoler les absences et les échecs de conversion

Une valeur Silver `NULL` peut venir d'un champ CSV vide, d'un `NULL` SQL, d'un code d'absence validé ou d'une conversion qui a échoué. Ces causes ne signifient pas la même chose. Conserver un **registre de manquants** séparé, lié à la ligne Silver et au Bronze, avec colonne, valeur source, cause connue ou à confirmer, durée de la séquence manquante, machine, période, `batch_id` et statut métier. Le nom de la colonne est une donnée du registre ; ne multiplier les colonnes techniques du modèle que si elles servent vraiment aux usages.

```python
mesures = ["temperature_c", "pressure_bar", "rotation_mean_rpm"]
manquants = donnees.loc[donnees[mesures].isna().any(axis=1)].copy()
manquants["colonnes_absentes"] = manquants[mesures].apply(
    lambda ligne: [c for c in mesures if pd.isna(ligne[c])], axis=1
)
print(manquants.groupby("machine_code")[mesures].apply(lambda x: x.isna().sum()))
```

Compter **lignes concernées et cellules manquantes** par colonne, machine, lot et période. Sur le fichier Bronze de référence, `temperature_c` est vide 894 fois, `pressure_bar` 995 fois, `rotation_mean_rpm` 958 fois : ces chiffres **ne sont pas les comptes Silver** après une éventuelle consolidation. Repérer les séquences consécutives ; « un point isolé » et « un capteur absent pendant douze heures » appellent des décisions différentes. Une absence peut être un indice de panne de capteur ou d'arrêt machine.

**Prompt 5 au LLM — isoler sans remplir :**

> Génère une cellule et `silver/missing.py` qui listent les `NULL` Silver, les conversions en échec et les absences d'origine séparément. Produit un registre avec lien Bronze, machine, instant, variable, cause, longueur de la séquence et décision à demander. Affiche un graphique des manquants par machine et période, sans afficher de noms d'opérateurs. Vérifie que le nombre de lignes avec au moins une absence n'est pas confondu avec la somme des cellules absentes. Ne réalise aucune imputation à ce stade.

## 6. La remise obligatoire avant de passer à l'imputation

Placer les sorties d'une construction dans `artifacts/silver/<silver_run_id>/` et conserver dans un manifeste les `batch_id` Bronze utilisés, la version des règles, le commit ou la version du code, les dates de traitement et l'état de publication.

| Artefact | Ce qu'il doit permettre de vérifier |
| --- | --- |
| **Schéma 3FN + dictionnaire Silver** | Granularité, PK/FK, unités, types, règle de rapprochement `machine_id` / `machine_code`, questions ouvertes. |
| **Migration Alembic relue** | Création de `silver` sans modification du Bronze ; tables et contraintes réellement appliquées. |
| **Journal des transformations** | Avant/après, règle/version, nombre de conversions réussies et ratées, décisions métier. |
| **Registres des copies et conflits** | Clés candidates, checksums, groupes répétés, décision et lien vers **toutes** les lignes Bronze. |
| **Boxplots et registre d'atypies** | Groupe comparé, bornes utilisées, effectif, courbe temporelle pour les cas retenus à l'examen ; aucun effacement automatique. |
| **Registre des absences** | Causes distinctes, volumes par machine/variable/période, séquences et questions métier. |
| **Bilan de rapprochement** | Par table et par lot : lignes Bronze lues, Silver retenues, sources d'une consolidation, copies, conflits, échecs et lignes en attente ; expliquer chaque écart sans double comptage. |
| **Liste de questions et décisions métier** | Propriétaire de la réponse, hypothèse, date de validation, effets éventuels sur Silver et Gold. |

**Contrôle simple :** 15 machines du référentiel ne prouvent pas que toutes les `machine_id` des autres sources s'y trouvent. Lister les orphelins avant d'ajouter la FK ; aucun résultat ne doit disparaître à cause d'un `JOIN` interne non vérifié. Le Silver peut rester « en revue » tant que le fuseau ou les groupes de doublons ne sont pas décidés.

## 7. Choisir ensuite une stratégie d'imputation : cas Indusense

**Imputer** signifie écrire une **estimation** ; ni le Bronze ni l'observation originale Silver ne sont réécrits comme si l'estimation avait été mesurée. Exemple de support : `silver.measurement_estimate(telemetry_id, variable, estimated_value, method, rule_version, decided_at, evidence)` ou une vue dérivée. L'estimation ne devient disponible qu'après validation de sa règle. Un indicateur `was_missing` et la source de l'estimation accompagnent tout usage aval.

Les mini-tableaux suivants sont **inventés pour discuter la méthode**, en utilisant les variables du projet. Les valeurs et états de machine ne prétendent pas figurer dans les CSV livrés.

| Cas et petit extrait | Question métier décisive | Option et condition | Ce qu'il faut éviter |
| --- | --- | --- | --- |
| **A. Alerte à 08:00 :** `MACH-01` a `temperature_c=70` à 07:58, `71` à 07:59, `NULL` à 08:00. | La température varie-t-elle lentement ? Mesure reçue avant 08:00 ? Durée maximale acceptable ? | **Dernière valeur connue** `71`, avec âge `1 min`, si la machine reste dans le même état et si le métier valide le seuil. Sinon laisser vide / s'abstenir. | Utiliser une valeur reçue après 08:00. |
| **B. Rapport historique :** 10:00 `70`, 10:01 `NULL`, 10:02 `74`. | L'état était-il stable ? Le rapport est-il rétrospectif ? | **Interpolation** `72` pour décrire le passé, si le trou est court et encadré par deux mesures comparables. | Faire entrer `74` à 10:02 dans une alerte qu'on prétendait produire à 10:01. |
| **C. Pression absente pendant un arrêt planifié confirmé.** | La pression est-elle définie et mesurée à l'arrêt ? | **Laisser `NULL`**, noter « sans objet à l'arrêt » si le métier le confirme ; filtrer l'état dans un Gold limité à la marche. | Décréter `0 bar` sans mesure ni convention métier. |
| **D. Une température manque parmi trois machines du même modèle/régime :** `68`, `70`, `72`, `NULL`. | Les machines, unités, charges et périodes sont-elles vraiment comparables ? | **Médiane par groupe** `70` pour une vue descriptive validée ; pour un modèle, calculer la médiane sur le *train* seulement. | Mélanger des modèles ou effacer une surchauffe locale. |
| **E. Après une hausse de rotation, le capteur cesse de répondre.** | Le trou est-il lié à la panne recherchée ? Une autre mesure indépendante existe-t-elle ? | **Conserver l'absence**, indicateur de capteur indisponible, retour métier ou abstention du modèle si la variable est indispensable. | Imputer la médiane « normale » et faire disparaître le signal. |
| **F. `maintenance_type` absent ou code inconnu.** | Peut-on retrouver l'ordre de travail ? | **Catégorie `INCONNU` dans une vue d'analyse**, sans remplacer le texte initial ; corriger si preuve retrouvée. | Choisir le type le plus fréquent sans justification. |
| **G. Label « panne dans 48 h » encore non vérifié.** | La fenêtre de 48 h et le délai de consolidation sont-ils achevés ? | **Aucune imputation du label** ; garder la ligne pour plus tard, hors entraînement supervisé actuel. | Transformer « pas encore signalé » en `0` définitif. |

### Méthodes plus avancées : quand les envisager ?

- `SimpleImputer` (constante ou médiane) : point de comparaison simple **dans le pipeline d'entraînement**, après séparation temporelle et calcul des paramètres sur le train seulement.
- `KNNImputer` : voisins de mesures comparables après une définition de distance, d'unité et de régime ; vérifier qu'il apporte un gain réel et que les voisins n'utilisent pas le futur.
- `IterativeImputer` : estime une variable d'après d'autres variables ; plus difficile à expliquer et à contrôler, à réserver à une évaluation motivée.
- **Exclusion d'une ligne d'un usage Gold** : possible si une entrée indispensable manque et qu'aucune estimation crédible n'existe ; expliquer l'effet de cette exclusion sur les pannes rares. Ne jamais effacer la ligne Bronze.

Pour une politique d'imputation partagée dans Silver, limiter les règles aux mesures et contextes que le métier a validés. Pour la prédiction des arrêts non planifiés à **48 h**, chaque variable calculée à l'instant de décision ne peut utiliser que les observations **déjà reçues**. Les statistiques apprises, la mise à l'échelle et les choix de modèles appartiennent au pipeline Gold, ajusté sur l'entraînement seul.

**Prompt 6 au LLM — préparer une décision, pas remplir tout le tableau :**

> À partir du registre des absences, propose par cas une méthode candidate, les informations métier à obtenir, les limites temporelles et la possibilité de ne pas imputer. Écris une table des décisions avec `variable`, `usage`, `machine/groupe`, `max_gap`, `méthode`, `version`, `validateur`, `statut`. Simule trois lignes : report causal d'une mesure récente, interpolation exclusivement rétrospective, absence à conserver. Montre côte à côte valeur originale, estimation, indicateur `was_missing`, motif et lien Bronze. Ne modifie pas les tables source et ne produis aucun label de panne.

## 8. Ajouter les raccourcis au Makefile et montrer une sortie

Conserver les cibles `migration` et `migrate` de l'atelier Bronze. Ajouter les suivantes : le notebook appelle les **mêmes fonctions** que les commandes, afin de ne pas maintenir deux pipelines concurrents.

```make
.PHONY: silver-check silver-build silver-profile silver-report

silver-check:
	uv run --env-file .env python -m silver.build --check

silver-build:
	uv run --env-file .env python -m silver.build --bronze-batch "$(batch)"

silver-profile:
	uv run --env-file .env python -m silver.profile --silver-run "$(run)"

silver-report:
	uv run --env-file .env python -m silver.report --silver-run "$(run)"
```

Ordre : `make silver-check`, revue du modèle et des décisions, `uv run --env-file .env alembic revision -m "create silver"` pour **écrire la migration initiale manuelle**, puis `make migrate` et `make silver-build batch=<UUID>`. La cible `make migration m="..."` avec autogénération sert aux évolutions ultérieures et son résultat est toujours relu. Les modules `silver.build`, `silver.profile` et `silver.report` sont les fichiers que les prompts précédents font créer ; la cible `silver-build` doit refuser un `batch` absent ou un lot non admissible. `make silver-profile run=<UUID>` génère les graphiques et registres ; `make silver-report run=<UUID>` met en forme le bilan. Adapter ces noms si la classe a choisi d'autres modules, mais garder le même ordre de contrôle.

**Exemple de fragment de rapport de diagnostic** fondé sur le fichier de référence, **avant décision de consolidation** et sans prétendre qu'un Silver a déjà été exécuté :

```markdown
# Diagnostic Silver — télémétrie, construction <silver_run_id>

Entrée : bronze.telemetry, batch_id=<UUID réel>, checksum_version=json-values-v1
Source analysée : datas/telemetry.csv ; 135 626 enregistrements
Couples (machine_id, timestamp) distincts : 134 280
Groupes répétés : 1 340, dont 1 334 doubles et 6 triples
Lignes supplémentaires par rapport à une ligne par couple : 1 346
Copies strictes dans ce fichier selon les valeurs source : 0
Décision de consolidation : EN ATTENTE de validation métier

Absences dans le fichier source :
temperature_c=894 ; pressure_bar=995 ; rotation_mean_rpm=958
Mesures Silver retenues / conflits / estimations : <à remplir après exécution>
Figures : boxplot_temperature_par_modele.png ; courbe_48h_cas_revu.png
```

Le nombre `134 280` décrit les **clés candidates** du fichier, pas le volume Silver obligatoire. Si le métier juge que deux lectures à la même heure sont distinctes, les deux peuvent rester dans Silver et leurs sources doivent rester accessibles. Les registres et le bilan de rapprochement exposent la décision réellement appliquée.

## 9. Déroulé court de l'atelier et vérifications

1. **Afficher** les quatre sources Bronze et le `batch_id` choisi ; lire le rapport d'ingestion et relever les incertitudes.
2. **Dessiner** Machine → Télémétrie, puis ajouter Incident, Maintenance et les liens de provenance ; argumenter la 3FN.
3. **Écrire** le contrat de transformation, créer et appliquer la migration Silver ; contrôler les types en base.
4. **Comparer** les checksums et les couples machine–heure ; présenter les groupes répétés au métier avant de choisir une règle.
5. **Tracer** les boxplots par groupe et examiner quelques points sur des courbes de 48 h ; isoler ensuite les manquants et les erreurs de conversion.
6. **Remettre** les artefacts du temps A. Discuter les sept cas d'imputation, simuler uniquement les règles validées, puis préparer la suite Gold.

**Question finale pour les stagiaires :** deux lignes `MACH-01` à la même heure affichent des températures différentes. Quelles preuves faudrait-il pour les moyenner ? Réponse attendue : granularité réelle, capteur/source, cadence et horodatage, réémission éventuelle, validation métier de l'agrégation et conservation des deux provenances. Une moyenne sans ces éléments crée une nouvelle donnée qui a l'air certaine.

## Références techniques

- [PostgreSQL : clés et contraintes](https://www.postgresql.org/docs/current/ddl-constraints.html) ; [Alembic : autogénération et revue des migrations](https://alembic.sqlalchemy.org/en/latest/autogenerate.html).
- [pandas : boxplots par groupe](https://pandas.pydata.org/docs/reference/api/pandas.DataFrame.boxplot.html) ; [interpolation et limites](https://pandas.pydata.org/docs/reference/api/pandas.Series.interpolate.html).
- [scikit-learn : valeurs manquantes et indicateurs](https://scikit-learn.org/stable/modules/impute.html) ; [prévenir les fuites entre entraînement et test](https://scikit-learn.org/stable/common_pitfalls.html).
- Dans ce dossier : `14_bronze_vers_silver_guide_stagiaires.md` et `20_imputation_cas_metier_Indusense.md` pour les discussions avec le métier.
