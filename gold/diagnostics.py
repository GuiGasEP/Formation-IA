"""Diagnostics du Gold : ce que les données permettent (ou non) d'apprendre, avant de modéliser.

Ces fonctions DÉCRIVENT : elles ne modifient jamais le Gold. Sauf mention contraire, elles se calculent sur `train`
seulement, pour ne pas préparer le test avec ce que l'on y a vu.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from . import contract as C
from .build import MEASURES, SilverData, add_label


def lag_incident_intervention(stops: pd.DataFrame) -> pd.DataFrame:
    """Délai (jours) entre l'incident (`debut_arret`) et le début de l'intervention réactive, par arrêt."""
    out = stops[["machine_code", "debut_arret", "debut_intervention", "fin_intervention"]].sort_values("debut_arret").copy()
    out["delai_jours"] = (out["debut_intervention"] - out["debut_arret"]).dt.total_seconds() / 86400
    out["duree_panne_en_cours_jours"] = (out["fin_intervention"] - out["debut_arret"]).dt.total_seconds() / 86400
    return out.reset_index(drop=True)


def monthly_overview(data: SilverData) -> pd.DataFrame:
    """Par mois : incidents, incidents graves (>= 4), arrêts déclarés, interventions réactives enregistrées.

    Sert à voir si l'absence de pannes en fin d'historique est un fait (moins d'incidents) ou un artefact (interventions pas encore saisies).
    """
    month = lambda s: s.dt.tz_convert("UTC").dt.strftime("%Y-%m")
    inc = data.incidents
    react = data.maintenance[data.maintenance["maintenance_type"] == "reactive"]
    table = pd.DataFrame({
        "incidents": inc.groupby(month(inc["occurred_at"])).size(),
        "incidents_graves": inc[inc["severity"] >= 4].groupby(month(inc[inc["severity"] >= 4]["occurred_at"])).size(),
        "arrets_declares": data.stops.groupby(month(data.stops["debut_arret"])).size(),
        "interventions_reactives": react.groupby(month(react["maintenance_at"])).size(),
    })
    return table.fillna(0).astype(int).sort_index()


def aligned_profile(
    data: SilverData,
    ref_col: str = "debut_arret",
    offsets=range(-72, 49, 6),
    window_h: int = 6,
    baseline_h: int = C.BASELINE_H,
    baseline_gap_h: int = 72,
) -> pd.DataFrame:
    """Écart moyen (en écarts-types de la machine) de chaque mesure autour d'une date de référence, sur tous les arrêts.

    Pour chaque arrêt, la mesure moyenne des `window_h` heures qui finissent à `ref + offset` est comparée à la
    moyenne et à l'écart-type de la machine sur les `baseline_h` heures qui précèdent `ref - baseline_gap_h`.
    Si une panne avait un signe avant-coureur, les décalages négatifs s'écarteraient de 0 plus que leur erreur-type.
    """
    t = data.telemetry.sort_values(["machine_code", "observed_at"])
    by_machine = {code: grp.set_index("observed_at") for code, grp in t.groupby("machine_code")}
    rows = []
    for _, stop in data.stops.iterrows():
        series = by_machine[stop["machine_code"]]
        ref = stop[ref_col].floor("h")
        base = series.loc[ref - pd.Timedelta(hours=baseline_gap_h + baseline_h): ref - pd.Timedelta(hours=baseline_gap_h)]
        if len(base) < C.BASELINE_MIN_H:
            continue
        for off in offsets:
            window = series.loc[ref + pd.Timedelta(hours=off - window_h + 1): ref + pd.Timedelta(hours=off)]
            for var in MEASURES:
                rows.append((off, var, (window[var].mean() - base[var].mean()) / base[var].std()))
    long = pd.DataFrame(rows, columns=["decalage_h", "variable", "z"])
    return (
        long.groupby(["decalage_h", "variable"])["z"].agg(moyenne="mean", erreur_type="sem", n="count").reset_index()
    )


def univariate_auc(df: pd.DataFrame, features: list[str], label: str = C.LABEL, within_machine: bool = False) -> pd.Series:
    """Pouvoir de séparation de chaque variable seule : AUC par les rangs (0,5 = aucun pouvoir ; 1 ou 0 = parfait).

    `within_machine=True` retire d'abord la moyenne de chaque machine : on mesure alors si une variable monte
    AVANT une panne chez une même machine, et non si certaines machines ont un niveau plus élevé que d'autres
    (un niveau élevé identifie une machine, ce n'est pas un signe avant-coureur).

    Descriptif seulement : les lignes positives voisines sont corrélées, donc ces AUC ne sont pas des intervalles de confiance.
    """
    y = df[label].to_numpy()
    res = {}
    for col in features:
        if not pd.api.types.is_numeric_dtype(df[col]) and not pd.api.types.is_bool_dtype(df[col]):
            continue
        x = df[col].astype("float64")
        raw = x[x.notna()]
        if raw.nunique() == 2 and raw.value_counts(normalize=True).min() < 0.02:
            continue  # indicateur quasi constant : son AUC ne reflète que des égalités, pas un signal (testé avant le centrage)
        if within_machine:
            x = x - x.groupby(df["machine_code"]).transform("mean")
        ok = x.notna().to_numpy()
        yy = y[ok]
        n1, n0 = int((yy == 1).sum()), int((yy == 0).sum())
        if n1 == 0 or n0 == 0 or x[ok].nunique() < 2:
            continue
        ranks = x[ok].rank(method="average").to_numpy()
        res[col] = (ranks[yy == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0)
    return pd.Series(res, name="auc").sort_values(key=lambda s: -(s - 0.5).abs())


def horizon_diagnostic(
    labeled: pd.DataFrame, stops: pd.DataFrame, fin_historique: pd.Timestamp, features: list[str], horizons=(6, 12, 24, 48, 72, 168),
) -> pd.DataFrame:
    """Pour chaque horizon : combien de positifs et quel est le meilleur pouvoir de séparation d'une variable seule (train).

    Deux AUC : brut (niveau absolu) et intra-machine (écart à la moyenne de la machine). Seul le second dit
    si une variable annonce une panne ; le premier peut seulement reconnaître une machine.
    """
    train = labeled[labeled[C.PARTITION] == "train"]
    rows = []
    for h in horizons:
        base = train[train["predicted_at"] < pd.Timestamp(C.VAL_START) - pd.Timedelta(hours=h)].drop(columns=[C.LABEL])
        lab = add_label(base, stops, fin_historique, horizon_h=h)
        lab = lab[lab[C.LABEL].notna()].astype({C.LABEL: "int8"})
        raw = univariate_auc(lab, features)
        within = univariate_auc(lab, features, within_machine=True)
        rows.append({
            "horizon_h": h, "lignes_positives": int(lab[C.LABEL].sum()), "part_de_1": round(float(lab[C.LABEL].mean()), 4),
            "meilleur_auc_brut": round(float(max(raw.iloc[0], 1 - raw.iloc[0])), 3), "variable_brute": raw.index[0],
            "meilleur_auc_intra_machine": round(float(max(within.iloc[0], 1 - within.iloc[0])), 3), "variable_intra": within.index[0],
            "variables_intra_hors_0.45_0.55": int(((within < 0.45) | (within > 0.55)).sum()), "variables_testees": len(within),
        })
    return pd.DataFrame(rows)


def redundant_features(train: pd.DataFrame, features: list[str], threshold: float = C.REDUNDANCY_THRESHOLD):
    """Jeu « réduit » : retire les variables constantes et celles trop corrélées à une variable déjà retenue.

    Sans le label : aucune fuite possible. Parcours dans l'ordre des colonnes : la première variable rencontrée
    est conservée, les suivantes qui lui ressemblent (|corrélation| > seuil) sont écartées.
    Retourne (variables conservées, {variable écartée: raison}).
    """
    numeric = [c for c in features if pd.api.types.is_numeric_dtype(train[c]) or pd.api.types.is_bool_dtype(train[c])]
    num = train[numeric].astype("float64")
    corr = num.corr().abs()
    kept, dropped = [], {}
    for col in numeric:
        if num[col].nunique() < 2:
            dropped[col] = "constante sur le train"
            continue
        twin = next((k for k in kept if corr.loc[col, k] > threshold), None)
        if twin is None:
            kept.append(col)
        else:
            dropped[col] = f"corrélée à {twin} (|r| = {corr.loc[col, twin]:.2f})"
    non_numeric = [c for c in features if c not in numeric]
    kept_set = set(kept) | set(non_numeric)
    return [c for c in features if c in kept_set], dropped
