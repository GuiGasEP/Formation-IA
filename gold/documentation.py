"""Documentation du Gold : dictionnaire des données et fiche du dataset, générés depuis le code et le manifeste.

Pourquoi les générer : une documentation écrite à la main dérive du code. Ici, chaque colonne du fichier a une ligne
dans le dictionnaire (un test le vérifie), et la fiche est reconstruite à partir du manifeste de la version.
"""

from __future__ import annotations

import re

import pandas as pd

from . import contract as C

_VAR = {
    "temperature_c": ("température", "°C"),
    "pressure_bar": ("pression", "bar"),
    "voltage_mean_v": ("tension moyenne", "V"),
    "rotation_mean_rpm": ("rotation moyenne", "tr/min"),
    "pieces_produced": ("pièces produites", "pièces/heure"),
}
_STAT = {"mean": "moyenne", "std": "écart-type", "min": "minimum", "max": "maximum"}
_V = "|".join(_VAR)  # motif des noms de mesures
_TYPE_FR = {
    "surchauffe": "surchauffe", "baisse_pression": "baisse de pression", "vibration": "vibration",
    "bruit_mecanique": "bruit mécanique", "surconsommation": "surconsommation", "blocage_mecanique": "blocage mécanique",
    "alarme_capteur": "alarme capteur", "arret_urgence": "arrêt d'urgence", "defaut_qualite": "défaut qualité",
}
_CAUSAL = "Causale : n'utilise que des informations reçues à l'instant t ou avant."


def describe_column(name: str) -> dict:
    """Groupe, rôle, description et justification d'une colonne, d'après son nom."""

    def row(groupe, role, description, pourquoi):
        return {"groupe": groupe, "role": role, "description": description, "pourquoi": pourquoi}

    fixed = {
        "prediction_id": row("clé", "clé", "Identifiant de la ligne : machine + heure UTC (AAAAMMJJTHH).", "Clé unique de traçabilité ; jamais une variable."),
        "machine_code": row("clé", "clé", "Machine concernée (MACH-01 à MACH-15).", "Clé technique pour regrouper et relier ; identifiant, pas une cause : jamais une variable."),
        "predicted_at": row("clé", "clé", "Instant de prédiction, heure pleine UTC. Les variables n'utilisent que des informations <= cet instant.", "Axe du temps ; sert aux découpages temporels."),
        C.LABEL: row("cible", "cible", "1 si un arrêt non planifié de la machine débute dans ]t ; t + 48 h], 0 sinon (int8). NULL, uniquement dans gold_non_mur.parquet, si la fenêtre n'est pas encore connaissable.", "Cible demandée par le métier (anticiper 48 h). Jamais forcée à 0 quand elle est inconnue."),
        C.PARTITION: row("appui", "appui", "Partition : train, val, test, purge, en_panne ou non_mur (voir la fiche).", "Découpage temporel honnête, avec zones à exclure ; jamais une variable."),
        "panne_en_cours": row("appui", "appui", "Vrai si, à t, un arrêt est déclaré (debut_arret <= t) et l'intervention n'est pas terminée. Calculé a posteriori.", "Hors périmètre d'usage (pas d'alerte sur une machine déjà déclarée en panne) et label 0 ambigu : ces lignes forment la partition en_panne. Pour construire les jeux, jamais une variable."),
        "episode_id": row("appui", "appui", "Machine + nombre de pannes déclarées à t (ex. MACH-05-E02). Délimite les périodes entre deux pannes.", "Unité de validation croisée par épisode : une panne et ses lignes voisines ne sont pas séparées. Calculé a posteriori (on sait qu'un incident était une panne grâce à l'intervention enregistrée plus tard) : pour construire et évaluer les jeux, jamais une variable."),
    }
    if name in fixed:
        return fixed[name]

    if name in _VAR:
        label, unit = _VAR[name]
        return row("mesure à l'instant t", "variable", f"{label.capitalize()} à t ({unit}). Valeur reportée de la dernière observation si la mesure manquait (voir *_was_missing).", _CAUSAL)

    if m := re.fullmatch(rf"({_V})_(mean|std|min|max)_(\d+)h", name):
        label = _VAR[m[1]][0]
        return row("fenêtre glissante", "variable", f"{_STAT[m[2]].capitalize()} de la {label} sur les {m[3]} dernières heures (t inclus).", _CAUSAL + " Calculée si au moins 75 % des heures sont renseignées.")
    if m := re.fullmatch(rf"({_V})_delta_24h", name):
        return row("tendance", "variable", f"Écart de la {_VAR[m[1]][0]} entre t et t - 24 h.", _CAUSAL + " Un écart par rapport à la veille capte une dérive.")
    if m := re.fullmatch(rf"({_V})_slope_24h", name):
        return row("tendance", "variable", f"Pente (moindres carrés, par heure) de la {_VAR[m[1]][0]} sur les 24 dernières heures.", _CAUSAL + " Un signe de dérive plus lisse que le delta.")
    if m := re.fullmatch(rf"({_V})_z_now", name):
        return row("relatif à la machine", "variable", f"Écart de la {_VAR[m[1]][0]} à t, en écarts-types de la machine (référence : 30 jours arrêtés 48 h avant t).", "Rend les machines comparables ; la référence exclut les 48 dernières heures pour ne pas se comparer à soi-même.")
    if m := re.fullmatch(rf"({_V})_z_mean_24h", name):
        return row("relatif à la machine", "variable", f"Écart de la moyenne 24 h de la {_VAR[m[1]][0]}, en écarts-types de la machine (référence : 30 jours arrêtés 48 h avant t).", "Même idée que _z_now, moins sensible au bruit d'une heure.")
    if name in ("pressure_per_krpm", "pressure_per_krpm_mean_24h"):
        suffix = " (moyenne sur 24 h)" if name.endswith("24h") else ""
        return row("mesure à l'instant t" if not suffix else "fenêtre glissante", "variable", f"Pression divisée par la rotation, en bar pour 1 000 tr/min{suffix}.", _CAUSAL + " Une pression qui ne suit plus la rotation signale un défaut que ni l'une ni l'autre ne montre seule.")

    if name in ("model", "production_line", "criticality"):
        lab = {"model": "Modèle", "production_line": "Ligne de production", "criticality": "Criticité (LOW, MEDIUM, HIGH)"}[name]
        return row("machine", "variable", f"{lab} de la machine (texte).", "Attribut stable de la machine ; à encoder dans le pipeline du modèle, sur le train.")
    if name == "machine_age_days":
        return row("machine", "variable", "Ancienneté de la machine en jours depuis sa mise en service, à t.", _CAUSAL)
    if name == "utilization_rate":
        return row("machine", "variable", "Pièces produites sur la capacité horaire de la machine. Peut dépasser 1 : la capacité est une référence, pas un plafond (règle R21 du Silver).", _CAUSAL)
    if name == "utilization_rate_mean_24h":
        return row("machine", "variable", "Taux d'utilisation moyen sur les 24 dernières heures.", _CAUSAL)

    if m := re.fullmatch(r"incident_count_(24h|7d)", name):
        return row("incidents passés", "variable", f"Nombre d'incidents sur la machine dans les {m[1]} qui précèdent t (t inclus).", "Causal. Un incident n'est connu qu'à l'heure pleine qui le suit. Tous les incidents comptent : savoir qu'un incident deviendra une panne n'est possible que bien plus tard.")
    if m := re.fullmatch(r"incident_(.+)_count_(24h|7d)", name):
        return row("incidents passés", "variable", f"Nombre d'incidents de type « {_TYPE_FR.get(m[1], m[1])} » dans les {m[2]} qui précèdent t.", "Même règle que incident_count_*.")
    if m := re.fullmatch(r"incident_max_severity_(24h|7d)", name):
        return row("incidents passés", "variable", f"Gravité maximale (1 à 5) des incidents des {m[1]} qui précèdent t ; 0 s'il n'y en a aucun.", "Même règle que incident_count_*.")
    if name == "hours_since_last_incident":
        return row("incidents passés", "variable", "Heures écoulées depuis le dernier incident de la machine ; vide s'il n'y en a pas eu.", "Même règle que incident_count_*.")

    maint = {
        "days_since_last_maintenance": "Jours depuis le début de la dernière intervention (tout type) ; vide avant la première.",
        "days_since_last_reactive": "Jours depuis le début de la dernière intervention réactive ; vide avant la première.",
        "reactive_count_past": "Nombre d'interventions réactives commencées jusqu'à t.",
        "proactive_count_past": "Nombre d'interventions proactives commencées jusqu'à t.",
        "pieces_since_last_maintenance": "Pièces produites depuis le début de la dernière intervention (tout type) : mesure d'usure ; vide avant la première.",
        "run_hours_since_last_maintenance": "Heures de marche (machine pas à l'arrêt) depuis la dernière intervention : mesure d'usure ; vide avant la première.",
    }
    if name in maint:
        return row("historique de maintenance", "variable", maint[name], _CAUSAL + " Seules les interventions déjà commencées à t comptent.")

    if m := re.fullmatch(rf"({_V})_was_missing", name):
        return row("qualité", "variable", f"Vrai si la {_VAR[m[1]][0]} était absente à t et a été reportée depuis la dernière valeur connue.", "Signale au modèle qu'une valeur est estimée, jamais mesurée.")
    if m := re.fullmatch(rf"({_V})_gap_hours", name):
        return row("qualité", "variable", f"Âge en heures de la valeur reportée de la {_VAR[m[1]][0]} ; 0 si mesurée, vide si absente et non estimée.", "Une valeur reportée depuis 15 h est moins fiable qu'une valeur d'il y a 1 h.")
    if m := re.fullmatch(rf"({_V})_imputed_hours_24h", name):
        return row("qualité", "variable", f"Nombre d'heures reportées sur les 24 dernières heures pour la {_VAR[m[1]][0]}.", "Le report fabrique des plateaux qui fausseraient les écarts-types de fenêtre sans ce signal.")
    quality = {
        "machine_a_l_arret": "Vrai si la machine est en intervention ou à production nulle à t.",
        "production_nulle": "Vrai si aucune pièce n'a été produite à t.",
        "en_maintenance": "Vrai si t tombe pendant une intervention enregistrée.",
        "fenetre_48h_complete": "Vrai si la machine a au moins 48 heures d'historique à t (fenêtres 48 h complètes).",
    }
    if name in quality:
        return row("qualité", "variable", quality[name], _CAUSAL)
    raise KeyError(f"Colonne sans description : {name}")


def data_dictionary(df: pd.DataFrame, reduced: list[str] | None = None) -> pd.DataFrame:
    """Une ligne par colonne du Gold, dans l'ordre du fichier."""
    reduced = set(reduced or [])
    rows = []
    for col in df.columns:
        d = describe_column(col)
        rows.append({
            "colonne": col, "groupe": d["groupe"], "role": d["role"], "type": str(df[col].dtype),
            "description": d["description"], "pourquoi": d["pourquoi"],
            "dans_jeu_reduit": (col in reduced) if d["role"] == "variable" else None,
        })
    return pd.DataFrame(rows)


def _table(df: pd.DataFrame) -> str:
    header = "| " + " | ".join(df.columns) + " |\n| " + " | ".join("---" for _ in df.columns) + " |\n"
    return header + "".join("| " + " | ".join(str(v) for v in r) + " |\n" for r in df.itertuples(index=False))


def gold_card(manifest: dict, dictionary: pd.DataFrame) -> str:
    """Fiche du dataset (Markdown) : ce qu'il contient, pourquoi, comment l'utiliser, ce qu'il ne dit pas."""
    p = manifest["parametres"]
    parts = pd.DataFrame(manifest["partitions"]).T.reset_index().rename(columns={"index": "partition"})
    parts = parts[["partition", "lignes", "du", "au", "labels_1", "labels_0", "signification"]]
    groups = dictionary[dictionary["role"] == "variable"].groupby("groupe", sort=False).size().rename("colonnes").reset_index()
    sets = manifest["jeux_de_variables"]
    lines = [
        f"# Gold Indusense — panne dans les 48 h (version {manifest['version']})",
        "",
        "## À quoi sert ce dataset",
        "Entraîner et évaluer un modèle qui prévient, 48 h à l'avance, un arrêt machine non planifié. "
        "Il est construit en lecture seule depuis le Silver et ne contient ni identité d'opérateur ni équipe.",
        "",
        f"- **Grain** : {manifest['grain']}.",
        f"- **Cible** : {manifest['cible']}.",
        f"- **Silver source** : run `{manifest['silver']['silver_run_id']}` ({manifest['silver']['rules_version']}).",
        f"- **Fin d'historique** : {p['fin_historique']} ; **consolidation** : {p['consolidation_h']} h "
        f"(plus long délai incident → intervention observé : {manifest['silver'].get('delai_max_incident_intervention_h')} h).",
        "",
        "## Fichiers",
        "- `gold.parquet` : lignes dont le label est connu (partitions train, val, test, purge, en_panne).",
        "- `gold_non_mur.parquet` : lignes dont le label n'est pas encore connaissable (label NULL, hors entraînement).",
        "- `gold_manifest.json` : cette fiche sous forme de données ; `gold_dictionary.csv` : une ligne par colonne.",
        "",
        "## Partitions",
        _table(parts),
        "## Variables",
        f"{len(manifest['colonnes_variables'])} variables, toutes causales. Jeu « réduit » : {len(sets.get('reduit', []))} "
        f"variables (|corr| ≤ {p['redundancy_threshold']} entre elles, choisies sans le label sur le train).",
        "",
        _table(groups),
        "Colonnes jamais utilisées comme variables : " + ", ".join(f"`{c}`" for c in [*C.KEYS, C.LABEL, C.PARTITION, *C.CONTEXT_COLUMNS]) + ".",
        "",
        "## Exclusions volontaires",
        *[f"- {x}" for x in manifest["colonnes_exclues"]],
        "",
        "## Protocole d'évaluation",
        *[f"{i}. {x}" for i, x in enumerate(manifest["protocole_evaluation"], 1)],
        "",
        "## Constats chiffrés de cette version",
        *[f"- **{k}** : {v}" for k, v in manifest["constats"].items()],
        "",
        "## Limites",
        *[f"- {x}" for x in manifest["limites"]],
        "",
        "## Questions ouvertes pour le métier",
        *[f"- {x}" for x in manifest["questions_ouvertes"]],
        "",
        "## Journal des changements",
        _table(pd.DataFrame(manifest["changelog"])[["version", "changement", "pourquoi"]]),
    ]
    return "\n".join(lines) + "\n"
