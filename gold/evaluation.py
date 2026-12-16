"""Protocole d'évaluation du Gold : folds temporels et métriques par alerte.

Pourquoi ce module existe : avec 25 pannes, un seul découpage train/val/test est fragile, et l'exactitude (accuracy)
est trompeuse (environ 99 % de lignes à 0). Ce qui compte pour l'usine : combien de pannes sont annoncées à temps,
avec quelle avance, et combien de fausses alertes par mois.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from . import contract as C

_HOUR_NS = 3_600 * 10**9


def _ns(series: pd.Series) -> np.ndarray:
    return series.dt.tz_convert("UTC").dt.tz_localize(None).astype("datetime64[ns]").to_numpy().astype("int64")


def temporal_folds(df: pd.DataFrame, stops: pd.DataFrame, n_folds: int = 3, purge_h: int = C.HORIZON_H) -> list[dict]:
    """Folds temporels extensibles, construits pour contenir autant de pannes à valider dans chaque bloc.

    Les pannes sont réparties en `n_folds + 1` blocs consécutifs de taille égale. Fold k : entraînement = tout ce qui
    précède le bloc k, validation = le bloc k. Une zone de `purge_h` heures précède chaque frontière (le label d'une ligne
    regarde 48 h devant elle). Seules les lignes train/val/test sont utilisées (ni purge, ni en_panne, ni non_mur).
    """
    usable = df[df[C.PARTITION].isin(C.USABLE_PARTITIONS)]
    last = usable["predicted_at"].max() + pd.Timedelta(hours=C.HORIZON_H)
    dates = stops.loc[stops["debut_arret"] <= last, "debut_arret"].sort_values().reset_index(drop=True)
    blocks = np.array_split(np.arange(len(dates)), n_folds + 1)
    bounds = [
        (dates[blocks[k - 1][-1]] + (dates[blocks[k][0]] - dates[blocks[k - 1][-1]]) / 2).floor("D")
        for k in range(1, n_folds + 1)
    ]
    edges = [*bounds, usable["predicted_at"].max() + pd.Timedelta(hours=1)]
    purge = pd.Timedelta(hours=purge_h)
    folds = []
    for k, start in enumerate(bounds):
        end = edges[k + 1]
        val_end = end if k == n_folds - 1 else end - purge
        folds.append({
            "fold": k + 1,
            "frontiere": start,
            "train_index": usable.index[usable["predicted_at"] < start - purge].to_numpy(),
            "val_index": usable.index[(usable["predicted_at"] >= start) & (usable["predicted_at"] < val_end)].to_numpy(),
            "pannes_train": int((dates < start).sum()),
            "pannes_val": int(((dates >= start) & (dates < end)).sum()),
        })
    return folds


def alert_metrics(
    df: pd.DataFrame,
    score: np.ndarray | pd.Series,
    stops: pd.DataFrame,
    threshold: float,
    horizon_h: int = C.HORIZON_H,
    refractory_h: int = C.ALERT_REFRACTORY_H,
) -> dict:
    """Métriques « par alerte » d'un score, sur des lignes utilisables.

    - Une ALERTE est émise quand le score dépasse le seuil ; après une alerte, les suivantes de la même machine sont
      masquées pendant `refractory_h` heures (on ne prévient pas l'atelier toutes les heures pour la même panne).
    - Une panne est DÉTECTÉE si au moins une ligne en alerte précède son début de moins de `horizon_h` heures.
    - Une alerte est FAUSSE si aucune panne de la machine ne débute dans les `horizon_h` heures qui suivent.
    Les fausses alertes sont rapportées par mois pour le parc entier : c'est ce que l'atelier ressent.
    """
    d = df[["machine_code", "predicted_at"]].copy()
    d["alert"] = np.asarray(score, dtype="float64") >= threshold
    horizon = horizon_h * _HOUR_NS
    refractory = refractory_h * _HOUR_NS
    t_min, t_max = d["predicted_at"].min(), d["predicted_at"].max()
    months = max((t_max - t_min).total_seconds() / (30.44 * 86400), 1e-9)

    failures = detected = alerts = true_alerts = 0
    leads = []
    for code, grp in d.groupby("machine_code"):
        times = _ns(grp["predicted_at"])
        raw = np.sort(times[grp["alert"].to_numpy()])
        s = stops[stops["machine_code"] == code]
        stop_ns = np.sort(_ns(s["debut_arret"])) if len(s) else np.array([], dtype="int64")
        stop_ns = stop_ns[(stop_ns > times.min()) & (stop_ns <= times.max() + horizon)]
        for stop in stop_ns:
            failures += 1
            early = raw[(raw >= stop - horizon) & (raw < stop)]
            if len(early):
                detected += 1
                leads.append((stop - early.min()) / _HOUR_NS)
        last = None
        for a in raw:
            if last is not None and a - last < refractory:
                continue
            last = a
            alerts += 1
            true_alerts += int(((stop_ns > a) & (stop_ns <= a + horizon)).any())
    return {
        "pannes": failures,
        "pannes_detectees": detected,
        "taux_detection": round(detected / failures, 3) if failures else np.nan,
        "avance_mediane_h": round(float(np.median(leads)), 1) if leads else np.nan,
        "alertes": alerts,
        "alertes_vraies": true_alerts,
        "fausses_alertes": alerts - true_alerts,
        "fausses_alertes_par_mois": round((alerts - true_alerts) / months, 2),
    }
