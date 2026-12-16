"""Contrat du Gold : grain, cible, fenêtres, découpage temporel et colonnes interdites.

Chaque constante dit POURQUOI elle vaut ce qu'elle vaut : le contrat est la première documentation du Gold.
"""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GOLD_DIR = PROJECT_ROOT / "gold"

# Grain : une ligne = une machine à une heure pleine de télémétrie (instant de prédiction `predicted_at`).
KEYS = ["prediction_id", "machine_code", "predicted_at"]
LABEL = "label"
PARTITION = "partition"
# Colonnes d'appui qui ne sont JAMAIS des variables explicatives :
#  - panne_en_cours : sert à exclure des lignes (voir PARTITIONS) ;
#  - episode_id : identifiant de groupe pour une validation croisée par épisode.
CONTEXT_COLUMNS = ["panne_en_cours", "episode_id"]
NON_FEATURE_COLUMNS = [*KEYS, LABEL, PARTITION, *CONTEXT_COLUMNS]

# Cible : arrêt non planifié (`silver.v_arret_non_planifie.debut_arret`) dans l'intervalle ]t ; t + 48 h].
HORIZON_H = 48

# Délai de consolidation du signalement = 103 jours (2 472 h).
# Pourquoi : `debut_arret` est la date de l'INCIDENT, mais un arrêt n'entre dans la liste des pannes qu'une fois l'intervention
# réactive enregistrée. Ce délai incident -> intervention va de 1,7 jour (juin 2025) à 102,7 jours (février 2026) : il croît
# avec le temps. Un arrêt déclaré après mi-février n'a donc pas encore d'intervention dans les données, et lui donner
# label = 0 serait faux. Avec 0 h (valeur de la v1), toute la fin de l'historique recevait de faux 0.
# `load_silver` refuse de continuer si un délai observé dépasse cette valeur.
CONSOLIDATION_H = 103 * 24

WINDOWS_H = (6, 24, 48)  # fenêtres glissantes PASSÉES (instant t inclus) sur la télémétrie
MIN_PERIODS_RATIO = 0.75  # part minimale d'observations non nulles dans une fenêtre pour calculer sa statistique
TREND_H = 24  # horizon du delta et de la pente
INCIDENT_WINDOWS_H = {"24h": 24, "7d": 168}

# Normalisation par machine (z-scores causaux). Pourquoi : les machines ont des niveaux de base différents (trois modèles) ;
# 52 °C n'a pas le même sens partout. La référence est la moyenne et l'écart-type de la machine sur 30 jours, arrêtés
# 48 h AVANT t : la période récente que l'on juge n'entre pas dans sa propre référence.
BASELINE_H = 30 * 24
BASELINE_LAG_H = 48
BASELINE_MIN_H = 7 * 24

# Découpage temporel (UTC). Coupures choisies pour que validation et test contiennent chacun 4 pannes (avec 1er décembre /
# 1er février, ils n'en avaient que 3 et 1 une fois les lignes « en_panne » retirées). La consolidation de 103 jours borne
# l'historique étiqueté vers le 23 février 2026. Une zone « purge » de HORIZON_H précède chaque coupure : les labels de ces
# lignes regardent au-delà de la coupure, ils ne doivent servir ni à l'entraînement ni à l'évaluation.
VAL_START = "2025-10-01T00:00:00Z"
TEST_START = "2026-01-01T00:00:00Z"

# Partitions, par ordre de priorité d'attribution :
#  non_mur  : le label n'est pas encore connaissable (fin d'historique moins horizon et consolidation) ;
#  en_panne : un arrêt est déclaré et l'intervention n'est pas terminée (voir panne_en_cours) ;
#  purge    : à moins de 48 h avant une coupure ;
#  train / val / test : découpage temporel.
PARTITIONS = ("train", "val", "test", "purge", "en_panne", "non_mur")
USABLE_PARTITIONS = ("train", "val", "test")

REDUNDANCY_THRESHOLD = 0.95  # |corr| au-delà de laquelle une variable est jugée redondante (jeu « réduit »)

PARTITION_MEANING = {
    "train": "entraînement (avant la zone de purge qui précède la validation)",
    "val": "validation : réglage des hyperparamètres et du seuil d'alerte",
    "test": "test : évaluation finale, à ne consulter qu'une fois",
    "purge": "zone de 48 h avant une coupure : son label regarde au-delà ; à exclure partout",
    "en_panne": "arrêt déclaré, réparation non terminée : hors périmètre d'usage (pas d'alerte sur une machine déjà en panne) et label 0 ambigu ; à exclure de l'entraînement",
    "non_mur": "label pas encore connaissable (fin d'historique moins horizon et consolidation) ; label NULL, hors entraînement",
}

EVALUATION_PROTOCOL = [
    "Entraîner sur `train`, régler sur `val`, évaluer UNE fois sur `test`. Ne jamais utiliser `purge`, `en_panne` ni `non_mur`.",
    "Avec 25 pannes, compléter par des folds temporels extensibles (gold.evaluation.temporal_folds) ou une validation par `episode_id`.",
    "Scalers, encodeurs, seuils, sélection de variables guidée par le label et rééquilibrage (SMOTE) : ajustés sur l'entraînement SEUL, dans le pipeline du modèle.",
    "Ne jamais utiliser `machine_code`, `prediction_id`, `episode_id`, `panne_en_cours` ni `partition` comme variables (les deux dernières colonnes d'appui sont calculées a posteriori).",
    "Évaluer par ALERTE (gold.evaluation.alert_metrics) : pannes détectées, délai d'avance, fausses alertes par mois. L'exactitude (accuracy) est trompeuse avec ~1 % de lignes positives.",
    "Les lignes positives voisines ne sont pas indépendantes (une panne = environ 48 lignes) : ne pas les compter comme autant d'événements.",
]

LIMITS = [
    "25 pannes seulement : peu de positifs par partition, forte incertitude sur toute métrique.",
    "debut_arret est la date de l'incident déclaré par l'opérateur, pas une mesure de l'arrêt réel.",
    "Aucun signal net de la télémétrie avant debut_arret dans ces données (moyennes sur 24 h) : la cible à 48 h pourrait être peu prévisible par les seules mesures.",
    "Le pouvoir de séparation vient surtout de l'historique de maintenance, variables lentes et liées au temps : à surveiller (non-stationnarité).",
    "Le délai de consolidation (103 jours) retire plus d'un quart de l'historique (le plus récent) de l'entraînement.",
    "Les valeurs imputées (report de la dernière valeur) sont signalées par *_was_missing, *_gap_hours et *_imputed_hours_24h.",
    "Le jeu de variables « réduit » est choisi sans le label, mais sur les corrélations du train : à réviser si le train change.",
]

# Évaluation « par alerte » : une alerte déjà émise masque les suivantes pendant ce délai.
ALERT_REFRACTORY_H = 48

# Aucune de ces racines ne doit apparaître dans un nom de colonne du Gold (identité de l'opérateur, équipe, texte libre, traçabilité).
FORBIDDEN_FRAGMENTS = (
    "operator", "badge", "shift", "equipe", "comment", "name", "incident_id", "silver_run", "batch", "pseudo",
)

# Journal des changements : chaque ligne dit CE QUI change et POURQUOI.
CHANGELOG = [
    {
        "version": "48h-v1",
        "changement": "Première version : une ligne par machine et par heure, cible « panne dans les 48 h », variables causales, partitions train/val/test + purge.",
        "pourquoi": "Poser un Gold canonique, sans fuite d'identité ni d'avenir, versionné avec DVC.",
    },
    {
        "version": "48h-v2",
        "changement": "Consolidation 0 h -> 103 jours.",
        "pourquoi": "Le délai incident -> intervention atteint 102,7 jours : les arrêts déclarés après mi-février ne sont pas encore observables. L'ancien 0 h donnait de faux labels 0 (et expliquait l'absence de panne après le 17 février).",
    },
    {
        "version": "48h-v2",
        "changement": "Coupures val/test : 2025-12-01 et 2026-02-01 -> 2025-10-01 et 2026-01-01.",
        "pourquoi": "Une fois les lignes en_panne retirées et la consolidation appliquée, l'ancien découpage ne laissait que 3 pannes en validation et 1 en test. Le nouveau en met 4 dans chacune (train : 13).",
    },
    {
        "version": "48h-v2",
        "changement": "Incidents : tous les incidents passés sont comptés (la v1 écartait ceux liés à un arrêt non planifié).",
        "pourquoi": "Ce lien n'est connu qu'à l'enregistrement de l'intervention, jusqu'à 102 jours plus tard : l'utiliser pour trier les incidents d'une ligne passée utilisait l'avenir. Aucune ligne ne voit dans son passé l'incident de sa propre panne (il est postérieur à t), donc la cible n'est pas exposée. Le test de causalité tronque désormais aussi les arrêts, pour rendre cette erreur détectable.",
    },
    {
        "version": "48h-v2",
        "changement": "Colonne panne_en_cours et partition en_panne (de debut_arret à la fin de l'intervention).",
        "pourquoi": "Entre l'incident et l'intervention (49 jours en moyenne) un arrêt est déclaré et non réparé. La machine y produit comme d'habitude et sa télémétrie n'y diffère pas de façon mesurable, mais le label 0 n'y veut dire que « pas de NOUVELLE panne » : la machine est déjà déclarée en panne. On ne veut pas d'alerte sur une machine déjà déclarée en panne (hors périmètre d'usage), et ces lignes (18 % de l'historique) rendent le 0 ambigu à l'entraînement. Exclusion réversible : la colonne panne_en_cours reste dans le fichier.",
    },
    {
        "version": "48h-v2",
        "changement": "Colonne episode_id (jamais une variable).",
        "pourquoi": "Avec 25 pannes, un découpage temporel unique est trop fragile. L'épisode (période entre deux pannes d'une machine, calculé sur le passé seul) permet une validation croisée où une panne et ses lignes voisines ne sont jamais séparées.",
    },
    {
        "version": "48h-v2",
        "changement": "Variables ajoutées : z-scores par machine (référence 30 jours arrêtée 48 h avant t), usure (pièces et heures de marche depuis la dernière maintenance), temps depuis le dernier incident, rapport pression/rotation, heures imputées sur 24 h.",
        "pourquoi": "Rendre les niveaux comparables entre machines, représenter l'usure, et signaler au modèle les plateaux fabriqués par le report de la dernière valeur.",
    },
    {
        "version": "48h-v2",
        "changement": "Jeu de variables « réduit » (hors redondances) déclaré dans le manifeste.",
        "pourquoi": "Plus de cent colonnes pour 25 pannes favorisent le surapprentissage. La sélection se fait sans regarder le label (corrélation entre variables, partition train seule), donc sans fuite.",
    },
    {
        "version": "48h-v2",
        "changement": "Dictionnaire des données, fiche du dataset et protocole d'évaluation (gold/evaluation.py : folds temporels, métriques par alerte).",
        "pourquoi": "Qu'une personne qui reprend le Gold sache ce que chaque colonne veut dire, pourquoi elle est là, et comment évaluer honnêtement un modèle.",
    },
]

# Questions que les données ne permettent pas de trancher : à poser au métier.
OPEN_QUESTIONS = [
    "Pourquoi le délai entre l'incident et l'intervention réactive passe-t-il de 2 jours (juin 2025) à 102 jours (février 2026) ? File d'attente de réparation, ou appariement incident -> intervention discutable ? Le lien a été jugé valide, mais pas qu'il désigne « la » réparation.",
    "La télémétrie ne montre aucun écart notable autour de debut_arret (moyennes sur 24 h, écart à la machine : jamais ≥ 0,5 écart-type avec |t| ≥ 2, avant comme après). Attention : des fenêtres de 6 h donnent de faux signaux, car les incidents se déclarent à des heures de la journée proches et la télémétrie a un cycle journalier. Une panne n'est peut-être pas prévisible 48 h à l'avance avec ces seules mesures : `debut_arret` est-elle déjà le début de la panne ?",
    "Les variables d'historique de maintenance (jours depuis la dernière intervention réactive, nombre d'interventions réactives passées) séparent le mieux les lignes positives, de façon stable du train à la validation et au test. Cycle de maintenance réel, ou façon dont incidents et interventions sont appariés ? À comprendre avant de s'y fier.",
    "Que fait la machine entre l'incident et l'intervention (49 jours en moyenne) ? Elle produit normalement : est-elle réellement « à l'arrêt » ?",
    "Un délai de consolidation de 103 jours est-il acceptable pour l'usage prévu, sachant que plus d'un quart de l'historique le plus récent reste sans label ?",
]
