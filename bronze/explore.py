"""Exploration visuelle d'un lot Bronze, en prévision de Silver.

Tout est en LECTURE SEULE : on relit un lot (`batch_id`) depuis PostgreSQL et on convertit les types
uniquement en mémoire pour analyser. Rien n'est réécrit en Bronze : les conversions « officielles »
(et les décisions sur doublons, absences, aberrations) appartiennent à Silver.
"""

from __future__ import annotations

from uuid import UUID

import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.engine import Engine

from bronze.contract import SOURCES
from bronze.models import SOURCE_MODELS

MEASURES = ["temperature_c", "pressure_bar", "voltage_mean_v", "rotation_mean_rpm", "pieces_produced"]
SENSOR_MEASURES = MEASURES[:4]
INCIDENT_FLAGS = [f for f in SOURCES["releves_incidents"].fields if f.startswith("type_")]


def _read(engine: Engine, table: str, batch_id: UUID) -> pd.DataFrame:
    model = SOURCE_MODELS[table]
    columns = [getattr(model, name) for name in SOURCES[table].fields]
    query = select(model.source_record_index, *columns).where(model.batch_id == batch_id).order_by(model.source_record_index)
    with engine.connect() as connection:
        return pd.read_sql(query, connection)


def _numeric(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce")


def load_frames(engine: Engine, batch_id: UUID) -> dict[str, pd.DataFrame]:
    """Quatre DataFrames typés (en mémoire seulement) pour un lot donné."""
    telemetry = _read(engine, "telemetry", batch_id)
    telemetry["ts"] = pd.to_datetime(telemetry["timestamp"], errors="coerce")
    for column in MEASURES:
        telemetry[column] = _numeric(telemetry[column])

    incidents = _read(engine, "releves_incidents", batch_id)
    incidents["at"] = pd.to_datetime(incidents["date"] + " " + incidents["time"], errors="coerce")
    incidents["severity"] = _numeric(incidents["severity"]).astype("Int64")
    for column in INCIDENT_FLAGS:
        incidents[column] = _numeric(incidents[column]).astype("Int64")

    machine = _read(engine, "machine", batch_id)
    machine["commissioning_date"] = pd.to_datetime(machine["commissioning_date"], errors="coerce")
    for column in ("max_daily_capacity", "max_hourly_capacity_pieces"):
        machine[column] = _numeric(machine[column])

    maintenance = _read(engine, "maintenance", batch_id)
    maintenance["at"] = pd.to_datetime(maintenance["maintenance_at"], utc=True, errors="coerce").dt.tz_localize(None)
    maintenance["duration_hours"] = _numeric(maintenance["duration_hours"])

    return {"telemetry": telemetry, "releves_incidents": incidents, "machine": machine, "maintenance": maintenance}


def overview(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Vue d'ensemble : taille et part de valeurs absentes de chaque table (hors colonnes techniques)."""
    rows = []
    for table, frame in frames.items():
        source = frame[list(SOURCES[table].fields)]
        missing = int((source.isna() | (source == "")).sum().sum())
        rows.append(
            {
                "table": table,
                "lignes": len(frame),
                "champs source": source.shape[1],
                "cellules": source.size,
                "cellules absentes": missing,
                "% absentes": round(100 * missing / source.size, 2),
            }
        )
    return pd.DataFrame(rows)


def iqr_outliers(telemetry: pd.DataFrame, factor: float = 1.5) -> pd.DataFrame:
    """Valeurs hors de [Q1 - k*IQR ; Q3 + k*IQR] : un signal à examiner, pas une erreur avérée."""
    rows = []
    for column in MEASURES:
        values = telemetry[column].dropna()
        q1, q3 = values.quantile([0.25, 0.75])
        spread = q3 - q1
        low, high = q1 - factor * spread, q3 + factor * spread
        outside = int(((values < low) | (values > high)).sum())
        rows.append(
            {
                "mesure": column,
                "min": values.min(),
                "Q1": q1,
                "médiane": values.median(),
                "Q3": q3,
                "max": values.max(),
                "borne basse": low,
                "borne haute": high,
                "hors bornes": outside,
                "% hors bornes": round(100 * outside / len(values), 2),
            }
        )
    return pd.DataFrame(rows).set_index("mesure")


def telemetry_kpis(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Indicateurs de qualité de la télémétrie, avec la lecture à en faire pour Silver."""
    t, machine = frames["telemetry"], frames["machine"]
    expected_hours = len(pd.date_range(t["ts"].min(), t["ts"].max(), freq="h"))
    distinct_hours = t.drop_duplicates(["machine_id", "ts"]).groupby("machine_id").size()
    key_duplicates = int(t.duplicated(["machine_id", "ts"]).sum())
    exact_duplicates = int(t.duplicated(["machine_id", "ts", *MEASURES]).sum())
    incomplete = int(t[MEASURES].isna().any(axis=1).sum())
    capacity = t.merge(machine[["machine_code", "max_hourly_capacity_pieces"]], left_on="machine_id", right_on="machine_code", how="left")
    above_capacity = int((capacity["pieces_produced"] > capacity["max_hourly_capacity_pieces"]).sum())
    outliers = int(iqr_outliers(t)["hors bornes"].sum())

    rows = [
        ("Période couverte", f"{t['ts'].min()} → {t['ts'].max()}", "Fuseau non indiqué dans la source : à trancher en Silver."),
        ("Machines", t["machine_id"].nunique(), "Toutes présentes aussi dans le référentiel `machine`."),
        ("Relevés", len(t), "Plus d'un relevé par heure et par machine (voir doublons)."),
        ("Heures attendues par machine (grille horaire)", expected_hours, "La source suit un pas horaire."),
        ("Heures distinctes présentes par machine (min–max)", f"{distinct_hours.min()}–{distinct_hours.max()}", "Aucun trou horaire si égal aux heures attendues."),
        ("Clés (machine, horodatage) en double", key_duplicates, "Même heure relevée plusieurs fois : règle de dédoublonnage à définir en Silver."),
        ("Doublons exacts (même machine, horodatage et mesures)", exact_duplicates, "Copies parfaites éventuelles (à rapprocher des empreintes `row_checksum`)."),
        ("Relevés avec ≥ 1 mesure absente", incomplete, "Imputation ou indicateur d'absence à décider ; ne pas mettre 0."),
        ("Relevés > capacité horaire déclarée", above_capacity, "Incohérence potentielle entre `pieces_produced` et le référentiel machine."),
        ("Valeurs hors bornes IQR (toutes mesures)", outliers, "Signaux à examiner : pannes réelles ou erreurs de capteur ?"),
    ]
    return pd.DataFrame(rows, columns=["Indicateur", "Valeur", "À retenir pour Silver"])


def pre_incident_deviation(
    telemetry: pd.DataFrame,
    events: pd.DataFrame,
    hours: int = 48,
    columns: list[str] | None = None,
) -> pd.DataFrame:
    """Pour chaque événement (machine, `at`) : moyenne des mesures sur les `hours` heures précédentes,
    exprimée en écarts-types par rapport à la moyenne de cette machine."""
    columns = columns or SENSOR_MEASURES
    baseline = telemetry.groupby("machine_id")[columns].agg(["mean", "std"])
    groups = {
        machine: (group["ts"].to_numpy(), group[columns].to_numpy())
        for machine, group in telemetry.sort_values("ts").groupby("machine_id")
    }
    window = np.timedelta64(hours, "h")
    rows = []
    for event in events.itertuples():
        if event.machine_id not in groups:
            continue
        times, values = groups[event.machine_id]
        start = np.searchsorted(times, np.datetime64(event.at) - window, side="left")
        stop = np.searchsorted(times, np.datetime64(event.at), side="left")
        if stop <= start:
            continue
        window_mean = np.nanmean(values[start:stop], axis=0)
        row = {"machine_id": event.machine_id, "at": event.at, "n_releves": stop - start}
        for position, column in enumerate(columns):
            mean, std = baseline.loc[event.machine_id, (column, "mean")], baseline.loc[event.machine_id, (column, "std")]
            row[column] = (window_mean[position] - mean) / std
        rows.append(row)
    return pd.DataFrame(rows)


def random_events(telemetry: pd.DataFrame, events: pd.DataFrame, seed: int = 0) -> pd.DataFrame:
    """Témoin : mêmes machines que les vrais événements, mais instants tirés au hasard sur la période."""
    rng = np.random.default_rng(seed)
    low, high = telemetry["ts"].min() + pd.Timedelta(hours=48), telemetry["ts"].max()
    span = int((high - low) / pd.Timedelta(hours=1))
    offsets = rng.integers(0, span, size=len(events))
    return pd.DataFrame({"machine_id": events["machine_id"].to_numpy(), "at": low + pd.to_timedelta(offsets, unit="h")})
