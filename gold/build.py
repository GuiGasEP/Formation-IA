"""Construction du Gold canonique « panne dans les 48 h » à partir du Silver.

Principes :
- lecture seule du Silver (aucune écriture en base) ;
- aucune donnée de l'opérateur (nom, badge, identifiant) ni d'équipe (`shift`) n'est lue, donc rien n'est recopié ;
- toute variable à l'instant t n'utilise que des informations reçues à t ou avant (causal) ;
- aucun scaler, encodeur ni rééquilibrage : ils appartiennent au pipeline du modèle, ajusté sur l'entraînement seul.
"""

from __future__ import annotations

import hashlib
import warnings
from dataclasses import dataclass, replace
from decimal import Decimal

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view
from sqlalchemy import text

from . import contract as C

MEASURES = ("temperature_c", "pressure_bar", "voltage_mean_v", "rotation_mean_rpm", "pieces_produced")
IMPUTED = ("temperature_c", "pressure_bar", "rotation_mean_rpm")  # variables couvertes par la politique d'imputation Silver
INCIDENT_TYPES = (
    "surchauffe", "baisse_pression", "vibration", "bruit_mecanique", "surconsommation",
    "blocage_mecanique", "alarme_capteur", "arret_urgence", "defaut_qualite",
)
STATS = ("mean", "std", "min", "max")
_HOUR_NS = 3_600 * 10**9
_DAY_NS = 24 * _HOUR_NS


@dataclass(frozen=True)
class SilverData:
    run: dict
    telemetry: pd.DataFrame
    estimates: pd.DataFrame
    machines: pd.DataFrame
    incidents: pd.DataFrame
    maintenance: pd.DataFrame
    stops: pd.DataFrame


@dataclass(frozen=True)
class GoldResult:
    labeled: pd.DataFrame  # label 0/1 connu : train / purge / val / test
    immature: pd.DataFrame  # label non encore mûr (fin de l'historique) : label NULL, hors entraînement
    params: dict


# ----------------------------------------------------------------------------- lecture du Silver
def _read(engine, sql: str) -> pd.DataFrame:
    with engine.connect() as conn:
        return pd.read_sql(text(sql), conn)


def _num(series: pd.Series) -> pd.Series:
    """Colonnes NUMERIC de PostgreSQL (Decimal) vers float64."""
    return pd.to_numeric(series.astype("object").map(lambda v: float(v) if isinstance(v, Decimal) else v))


def _utc(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series, utc=True).astype("datetime64[us, UTC]")


def load_silver(engine) -> SilverData:
    """Lit le Silver du dernier run SUCCEEDED publié. Refuse un Silver dont le dernier run n'est pas celui-là."""
    runs = _read(
        engine,
        "select silver_run_id, status, publication_status, rules_version, code_version, started_at "
        "from silver.run order by started_at desc",
    )
    ok = runs[(runs["status"] == "SUCCEEDED") & (runs["publication_status"] == "PUBLIE")]
    if ok.empty:
        raise RuntimeError("Aucun run Silver SUCCEEDED et PUBLIE : rien à transformer en Gold.")
    last = ok.iloc[0]
    if runs.iloc[0]["silver_run_id"] != last["silver_run_id"]:
        raise RuntimeError("Un run Silver plus récent n'est pas publié/réussi : les tables Silver peuvent être incohérentes.")
    run = {
        "silver_run_id": str(last["silver_run_id"]),
        "rules_version": last["rules_version"],
        "silver_code_version": last["code_version"],
        "started_at": last["started_at"].isoformat(),
    }

    tele = _read(
        engine,
        "select telemetry_id, machine_code, observed_at, temperature_c, temperature_c_was_missing, pressure_bar, "
        "pressure_bar_was_missing, voltage_mean_v, rotation_mean_rpm, rotation_mean_rpm_was_missing, pieces_produced, "
        "production_nulle, en_maintenance, machine_a_l_arret from silver.v_telemetry_completee",
    )
    tele["observed_at"] = _utc(tele["observed_at"])
    for col in ("temperature_c", "pressure_bar", "voltage_mean_v", "rotation_mean_rpm"):
        tele[col] = _num(tele[col])

    est = _read(engine, "select telemetry_id, variable, gap_hours from silver.measurement_estimate")
    est["gap_hours"] = _num(est["gap_hours"])

    mach = _read(
        engine,
        "select machine_code, commissioning_date, max_hourly_capacity_pieces, model, production_line, criticality "
        "from silver.machine",
    )
    mach["commissioning_date"] = pd.to_datetime(mach["commissioning_date"])

    # Colonnes énumérées une à une : `operator_id` et `shift` ne sont jamais lus.
    inc_cols = ", ".join(f"type_{t}" for t in INCIDENT_TYPES)
    inc = _read(engine, f"select incident_id, machine_code, occurred_at, severity, {inc_cols} from silver.incident")
    inc["occurred_at"] = _utc(inc["occurred_at"])

    mnt = _read(engine, "select machine_code, maintenance_at, maintenance_type from silver.maintenance")
    mnt["maintenance_at"] = _utc(mnt["maintenance_at"])

    stops = _read(
        engine,
        "select machine_code, debut_arret, debut_intervention, fin_intervention, related_incident_id "
        "from silver.v_arret_non_planifie",
    )
    for col in ("debut_arret", "debut_intervention", "fin_intervention"):
        stops[col] = _utc(stops[col])

    # Le délai de consolidation du contrat doit couvrir le plus long délai incident -> intervention observé.
    # Sinon un arrêt récent pourrait ne pas être encore connu et recevoir à tort label = 0.
    lag_h = (stops["debut_intervention"] - stops["debut_arret"]).dt.total_seconds().max() / 3600
    run["delai_max_incident_intervention_h"] = round(float(lag_h), 1)
    if lag_h > C.CONSOLIDATION_H:
        raise RuntimeError(
            f"Délai incident -> intervention observé ({lag_h:.0f} h) supérieur à la consolidation du contrat "
            f"({C.CONSOLIDATION_H} h) : augmenter CONSOLIDATION_H dans gold/contract.py."
        )

    return SilverData(run, tele, est, mach, inc, mnt, stops)


def truncate_silver(data: SilverData, t0: pd.Timestamp) -> SilverData:
    """Silver tel qu'il était connu à `t0` : sert à prouver qu'aucune variable ne regarde l'avenir.

    Un arrêt n'est connu que lorsque son intervention est enregistrée (`debut_intervention`), pas à la date de l'incident.
    """
    return replace(
        data,
        telemetry=data.telemetry[data.telemetry["observed_at"] <= t0],
        incidents=data.incidents[data.incidents["occurred_at"] <= t0],
        maintenance=data.maintenance[data.maintenance["maintenance_at"] <= t0],
        stops=data.stops[data.stops["debut_intervention"] <= t0],
    )


# ----------------------------------------------------------------------------- utilitaires
def _ns(series: pd.Series) -> np.ndarray:
    return series.dt.tz_convert("UTC").dt.tz_localize(None).astype("datetime64[ns]").to_numpy().astype("int64")


def _check_grid(t: pd.DataFrame) -> None:
    if t.duplicated(["machine_code", "observed_at"]).any():
        raise ValueError("La télémétrie contient des doublons machine x heure.")
    steps = t.groupby("machine_code", sort=False)["observed_at"].diff().dropna()
    if (steps != pd.Timedelta(hours=1)).any():
        raise ValueError("La grille horaire de la télémétrie n'est pas continue : fenêtres glissantes non fiables.")
    if (t["observed_at"].dt.minute != 0).any() or (t["observed_at"].dt.second != 0).any():
        raise ValueError("Instants de télémétrie attendus à l'heure pleine.")


def _min_periods(w: int) -> int:
    return max(2, int(np.ceil(C.MIN_PERIODS_RATIO * w)))


def _slope_per_hour(values: np.ndarray, groups: dict, w: int) -> np.ndarray:
    """Pente des moindres carrés sur les `w` dernières heures (instant t inclus) ; NaN si une valeur manque."""
    xc = np.arange(w) - (w - 1) / 2
    den = float((xc**2).sum())
    out = np.full(len(values), np.nan)
    for idx in groups.values():
        y = values[idx]
        if len(y) >= w:
            out[idx[w - 1:]] = sliding_window_view(y, w) @ xc / den
    return out


def _events_before(t_ns: np.ndarray, ev_ns: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Pour chaque instant t : nombre d'événements <= t et jours depuis le dernier (NaN s'il n'y en a pas)."""
    ev = np.sort(ev_ns)
    pos = np.searchsorted(ev, t_ns, side="right")
    since = np.full(len(t_ns), np.nan)
    has = pos > 0
    since[has] = (t_ns[has] - ev[pos[has] - 1]) / _DAY_NS
    return pos, since


# ----------------------------------------------------------------------------- variables (causales)
def build_features(data: SilverData) -> pd.DataFrame:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", pd.errors.PerformanceWarning)  # ~120 colonnes ajoutées une à une
        return _build_features(data).copy()


def _build_features(data: SilverData) -> pd.DataFrame:
    t = data.telemetry.sort_values(["machine_code", "observed_at"]).reset_index(drop=True)
    _check_grid(t)
    g = t.groupby("machine_code", sort=False)
    positions = g.indices
    t_ns = _ns(t["observed_at"])
    out = pd.DataFrame({"machine_code": t["machine_code"].astype("string"), "predicted_at": t["observed_at"]})
    out.insert(0, "prediction_id", (t["machine_code"] + "-" + t["observed_at"].dt.strftime("%Y%m%dT%H")).astype("string"))

    # Mesures à l'instant t (valeurs imputées incluses, signalées plus bas).
    for col in MEASURES:
        out[col] = t[col]

    # Fenêtres glissantes passées, instant t inclus.
    for w in C.WINDOWS_H:
        roll = g[list(MEASURES)].rolling(w, min_periods=_min_periods(w))
        for stat in STATS:
            res = getattr(roll, stat)().reset_index(level=0, drop=True)
            for col in MEASURES:
                out[f"{col}_{stat}_{w}h"] = res[col]

    # Tendances : écart à t - 24 h et pente sur les 24 dernières heures.
    for col in MEASURES:
        out[f"{col}_delta_{C.TREND_H}h"] = t[col].astype("float64") - g[col].shift(C.TREND_H).astype("float64")
        out[f"{col}_slope_{C.TREND_H}h"] = _slope_per_hour(t[col].to_numpy("float64"), positions, C.TREND_H)

    # Variables relatives à la machine : z-scores causaux.
    # Référence = moyenne et écart-type de la machine sur 30 jours, arrêtés 48 h avant t, pour que la période récente
    # que l'on juge n'entre pas dans sa propre référence. Une machine est comparée à elle-même, pas aux autres.
    for col in MEASURES:
        rolled = g[col].rolling(C.BASELINE_H, min_periods=C.BASELINE_MIN_H)
        base_mean = rolled.mean().reset_index(level=0, drop=True).groupby(t["machine_code"]).shift(C.BASELINE_LAG_H)
        base_std = rolled.std().reset_index(level=0, drop=True).groupby(t["machine_code"]).shift(C.BASELINE_LAG_H)
        base_std = base_std.where(base_std > 0)
        out[f"{col}_z_now"] = (t[col] - base_mean) / base_std
        out[f"{col}_z_mean_24h"] = (out[f"{col}_mean_24h"] - base_mean) / base_std

    # Rapport pression / rotation (en bar pour 1 000 tr/min) : une pression qui ne suit plus la rotation signale un défaut
    # que ni l'une ni l'autre ne montre seule.
    t["_pression_par_rotation"] = t["pressure_bar"] / t["rotation_mean_rpm"] * 1000
    out["pressure_per_krpm"] = t["_pression_par_rotation"]
    out["pressure_per_krpm_mean_24h"] = (
        t.groupby("machine_code", sort=False)["_pression_par_rotation"].rolling(24, min_periods=_min_periods(24)).mean()
        .reset_index(level=0, drop=True)
    )

    # Attributs machine et taux d'utilisation (la capacité sert de référence, pas de plafond).
    mach = data.machines.set_index("machine_code")
    for col in ("model", "production_line", "criticality"):
        out[col] = t["machine_code"].map(mach[col]).astype("string")
    commissioning = t["machine_code"].map(mach["commissioning_date"])
    out["machine_age_days"] = (t["observed_at"].dt.tz_localize(None) - commissioning).dt.days.astype("float64")
    capacity = t["machine_code"].map(mach["max_hourly_capacity_pieces"]).astype("float64")
    t["_utilisation"] = t["pieces_produced"] / capacity
    out["utilization_rate"] = t["_utilisation"]
    out["utilization_rate_mean_24h"] = (
        t.groupby("machine_code", sort=False)["_utilisation"].rolling(24, min_periods=_min_periods(24)).mean()
        .reset_index(level=0, drop=True)
    )

    # Tous les incidents passés sont comptés. Écarter ceux « liés à un arrêt » serait non causal : ce lien n'est connu qu'à
    # l'enregistrement de l'intervention, jusqu'à 102 jours plus tard. Et aucune ligne ne voit dans son passé l'incident de
    # sa propre panne (il est postérieur à t) : il n'y a pas de fuite de la cible à éviter.
    inc = data.incidents.copy()
    inc["bucket"] = inc["occurred_at"].dt.ceil("h")  # un incident est connu à partir de l'heure pleine qui le suit
    type_cols = [f"type_{x}" for x in INCIDENT_TYPES]
    for col in type_cols:
        inc[col] = inc[col].fillna(False).astype("int64")
    inc["n"] = 1
    per_hour = (
        inc.groupby(["machine_code", "bucket"])
        .agg(n=("n", "sum"), sev=("severity", "max"), **{c: (c, "sum") for c in type_cols})
        .reset_index()
        .rename(columns={"bucket": "observed_at"})
    )
    grid = t[["machine_code", "observed_at"]].merge(per_hour, on=["machine_code", "observed_at"], how="left")
    count_cols = ["n", *type_cols]
    grid[count_cols] = grid[count_cols].fillna(0)
    gg = grid.groupby("machine_code", sort=False)
    for label, w in C.INCIDENT_WINDOWS_H.items():
        sums = gg[count_cols].rolling(w, min_periods=1).sum().reset_index(level=0, drop=True)
        out[f"incident_count_{label}"] = sums["n"].astype("int16")
        for typ in INCIDENT_TYPES:
            out[f"incident_{typ}_count_{label}"] = sums[f"type_{typ}"].astype("int16")
        # 0 = aucun incident dans la fenêtre (la gravité va de 1 à 5).
        severity = gg["sev"].rolling(w, min_periods=1).max().reset_index(level=0, drop=True)
        out[f"incident_max_severity_{label}"] = severity.fillna(0).astype("int8")

    # Temps depuis le dernier incident (hors incidents liés à un arrêt), en heures ; NaN s'il n'y en a pas encore eu.
    since_incident = np.full(len(t), np.nan)
    for code, idx in positions.items():
        ev = _ns(inc.loc[inc["machine_code"] == code, "bucket"]) if len(inc) else np.array([], dtype="int64")
        since_incident[idx] = _events_before(t_ns[idx], ev)[1] * 24
    out["hours_since_last_incident"] = since_incident

    # Historique de maintenance connu à t (début d'intervention <= t).
    cols = {k: np.full(len(t), np.nan) for k in ("days_since_last_maintenance", "days_since_last_reactive")}
    counts = {k: np.zeros(len(t), dtype="int16") for k in ("reactive_count_past", "proactive_count_past")}
    for code, idx in positions.items():
        mm = data.maintenance[data.maintenance["machine_code"] == code]
        mm_ns = _ns(mm["maintenance_at"]) if len(mm) else np.array([], dtype="int64")
        react = _ns(mm.loc[mm["maintenance_type"] == "reactive", "maintenance_at"]) if len(mm) else mm_ns
        proact = _ns(mm.loc[mm["maintenance_type"] == "proactive", "maintenance_at"]) if len(mm) else mm_ns
        cols["days_since_last_maintenance"][idx] = _events_before(t_ns[idx], mm_ns)[1]
        pos_r, since_r = _events_before(t_ns[idx], react)
        cols["days_since_last_reactive"][idx] = since_r
        counts["reactive_count_past"][idx] = pos_r
        counts["proactive_count_past"][idx] = _events_before(t_ns[idx], proact)[0]
    for k, v in {**cols, **counts}.items():
        out[k] = v

    # Usure depuis la dernière maintenance (tout type) : pièces produites et heures de marche cumulées.
    # NaN avant la première maintenance connue : le départ réel du cycle est inconnu, on ne l'invente pas.
    pieces_since = np.full(len(t), np.nan)
    run_hours_since = np.full(len(t), np.nan)
    running = (~(t["machine_a_l_arret"].astype(bool))).to_numpy("float64")
    pieces_all = t["pieces_produced"].to_numpy("float64")
    for code, idx in positions.items():
        mm = np.sort(_ns(data.maintenance.loc[data.maintenance["machine_code"] == code, "maintenance_at"]))
        if not len(mm):
            continue
        tt = t_ns[idx]
        cum_p = np.concatenate([[0.0], np.cumsum(pieces_all[idx])])  # cum[i] = somme des lignes avant i
        cum_r = np.concatenate([[0.0], np.cumsum(running[idx])])
        last = np.searchsorted(mm, tt, side="right")
        ok = last > 0
        start = np.searchsorted(tt, mm[np.maximum(last - 1, 0)], side="left")  # première ligne >= la maintenance
        rows = np.arange(len(idx))
        pieces_since[idx[ok]] = (cum_p[rows + 1] - cum_p[start])[ok]
        run_hours_since[idx[ok]] = (cum_r[rows + 1] - cum_r[start])[ok]
    out["pieces_since_last_maintenance"] = pieces_since
    out["run_hours_since_last_maintenance"] = run_hours_since

    # Qualité : valeurs reportées, ancienneté du report, état machine.
    gap = data.estimates.pivot(index="telemetry_id", columns="variable", values="gap_hours")
    for col in IMPUTED:
        missing = t[f"{col}_was_missing"].astype(bool)
        out[f"{col}_was_missing"] = missing
        reported = t["telemetry_id"].map(gap[col]) if col in gap else pd.Series(np.nan, index=t.index)
        out[f"{col}_gap_hours"] = reported.where(missing, 0.0).astype("float64")  # 0 si observée, NaN si absente et non estimée
        # Le report de la dernière valeur fabrique des plateaux : ce nombre d'heures reportées sur 24 h permet au modèle
        # (ou à l'analyste) de s'en méfier dans les fenêtres de variance.
        out[f"{col}_imputed_hours_24h"] = (
            missing.astype("float64").groupby(t["machine_code"], sort=False).rolling(24, min_periods=1).sum()
            .reset_index(level=0, drop=True).astype("int8")
        )
    for col in ("machine_a_l_arret", "production_nulle", "en_maintenance"):
        out[col] = t[col].astype(bool)
    out["fenetre_48h_complete"] = (g.cumcount() >= max(C.WINDOWS_H) - 1).to_numpy()
    return out


# ----------------------------------------------------------------------------- cible et découpage
def add_label(
    feat: pd.DataFrame,
    stops: pd.DataFrame,
    fin_historique: pd.Timestamp,
    horizon_h: int | None = None,
    consolidation_h: int | None = None,
) -> pd.DataFrame:
    """label = 1 si un arrêt non planifié de la machine débute dans ]t ; t + horizon], 0 sinon.

    NULL si la fenêtre n'est pas mûre : t + horizon + consolidation doit tenir dans l'historique. La consolidation
    existe parce qu'un arrêt n'est connu qu'une fois son intervention enregistrée (voir gold/contract.py).
    """
    horizon_h = C.HORIZON_H if horizon_h is None else horizon_h
    consolidation_h = C.CONSOLIDATION_H if consolidation_h is None else consolidation_h
    t_ns = _ns(feat["predicted_at"])
    horizon = horizon_h * _HOUR_NS
    fin_ns = int(pd.Timestamp(fin_historique).tz_convert("UTC").tz_localize(None).to_datetime64().astype("datetime64[ns]").astype("int64"))
    mature = t_ns + horizon + consolidation_h * _HOUR_NS <= fin_ns
    hit = np.zeros(len(feat), dtype=bool)
    for code, idx in feat.groupby("machine_code", sort=False).indices.items():
        d = np.sort(_ns(stops.loc[stops["machine_code"] == code, "debut_arret"]))
        if not len(d):
            continue
        pos = np.searchsorted(d, t_ns[idx], side="right")  # premier arrêt strictement après t
        nxt = d[np.minimum(pos, len(d) - 1)]
        hit[idx] = (pos < len(d)) & (nxt <= t_ns[idx] + horizon)
    label = pd.array(np.where(hit, 1, 0), dtype="Int8")
    label[~mature] = pd.NA
    return feat.assign(**{C.LABEL: label})


def add_context(feat: pd.DataFrame, stops: pd.DataFrame) -> pd.DataFrame:
    """Ajoute `panne_en_cours` et `episode_id`, deux colonnes d'appui (jamais des variables).

    - panne_en_cours : t est entre `debut_arret` et la fin de l'intervention. Calculée A POSTERIORI : on sait qu'un incident
      était une panne parce que l'intervention a été enregistrée plus tard. Ces lignes sont exclues de l'entraînement : on
      ne veut pas d'alerte sur une machine déjà déclarée en panne, et le label 0 y signifie seulement « aucune NOUVELLE panne ».
    - episode_id : « machine + nombre de pannes déclarées à t », lui aussi calculé a posteriori. Il délimite les
      périodes entre deux pannes d'une même machine : unité d'une validation croisée sans fuite.
    Ces deux colonnes servent à CONSTRUIRE et ÉVALUER les jeux ; jamais d'entrée du modèle.
    """
    t_ns = _ns(feat["predicted_at"])
    in_outage = np.zeros(len(feat), dtype=bool)
    episode = np.empty(len(feat), dtype=object)
    for code, idx in feat.groupby("machine_code", sort=False).indices.items():
        s = stops[stops["machine_code"] == code].sort_values("debut_arret")
        starts, ends = _ns(s["debut_arret"]), _ns(s["fin_intervention"])
        for a, b in zip(starts, ends):
            in_outage[idx[(t_ns[idx] >= a) & (t_ns[idx] < b)]] = True
        k = np.searchsorted(np.sort(starts), t_ns[idx], side="right")
        episode[idx] = [f"{code}-E{n:02d}" for n in k]
    return feat.assign(panne_en_cours=in_outage, episode_id=pd.Series(episode, index=feat.index).astype("string"))


def add_partition(df: pd.DataFrame) -> pd.DataFrame:
    """Priorité : non_mur, en_panne, purge, puis train / val / test (voir gold/contract.py)."""
    t = df["predicted_at"]
    val, test = pd.Timestamp(C.VAL_START), pd.Timestamp(C.TEST_START)
    gap = pd.Timedelta(hours=C.HORIZON_H)
    part = np.select(
        [df[C.LABEL].isna(), df["panne_en_cours"], t < val - gap, t < val, t < test - gap, t < test],
        ["non_mur", "en_panne", "train", "purge", "val", "purge"],
        default="test",
    )
    return df.assign(**{C.PARTITION: pd.Series(part, index=df.index, dtype="string")})


def build_gold(data: SilverData, fin_historique: pd.Timestamp | None = None) -> GoldResult:
    fin = pd.Timestamp(fin_historique) if fin_historique is not None else data.telemetry["observed_at"].max()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", pd.errors.PerformanceWarning)
        df = add_partition(add_context(add_label(build_features(data), data.stops, fin), data.stops))
    df = df.sort_values(["predicted_at", "machine_code"]).reset_index(drop=True)
    immature = df[df[C.PARTITION] == "non_mur"].reset_index(drop=True)
    labeled = df[df[C.PARTITION] != "non_mur"].reset_index(drop=True)
    labeled[C.LABEL] = labeled[C.LABEL].astype("int8")
    params = {
        "horizon_h": C.HORIZON_H, "consolidation_h": C.CONSOLIDATION_H, "fin_historique": fin.isoformat(),
        "windows_h": list(C.WINDOWS_H), "min_periods_ratio": C.MIN_PERIODS_RATIO, "trend_h": C.TREND_H,
        "incident_windows_h": C.INCIDENT_WINDOWS_H, "val_start": C.VAL_START, "test_start": C.TEST_START,
        "baseline_h": C.BASELINE_H, "baseline_lag_h": C.BASELINE_LAG_H, "redundancy_threshold": C.REDUNDANCY_THRESHOLD,
    }
    return GoldResult(labeled, immature, params)


# ----------------------------------------------------------------------------- contrôles et documentation
def forbidden_columns(columns) -> list[str]:
    return [c for c in columns if any(f in c.lower() for f in C.FORBIDDEN_FRAGMENTS)]


def feature_columns(df: pd.DataFrame) -> list[str]:
    return [c for c in df.columns if c not in C.NON_FEATURE_COLUMNS]


def source_sha256() -> str:
    """Empreinte du code Gold (recette) : même code, même empreinte."""
    h = hashlib.sha256()
    for name in sorted(p.name for p in C.GOLD_DIR.glob("*.py")):
        h.update(name.encode())
        h.update((C.GOLD_DIR / name).read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()


def manifest(result: GoldResult, run: dict, feature_sets: dict | None = None, constats: dict | None = None,
             version: str = "") -> dict:
    """Ce que la version signifie. Aucune horloge : deux constructions identiques donnent le même fichier."""
    both = pd.concat([result.labeled, result.immature], ignore_index=True)
    table = (
        both.groupby(C.PARTITION, observed=True)
        .agg(lignes=("prediction_id", "size"), du=("predicted_at", "min"), au=("predicted_at", "max"),
             labels_1=(C.LABEL, lambda s: int((s == 1).sum())), labels_0=(C.LABEL, lambda s: int((s == 0).sum())))
        .reindex(list(C.PARTITIONS))
        .dropna(subset=["lignes"])
    )
    return {
        "version": version,
        "cible": "panne dans les 48 h = arret non planifie (silver.v_arret_non_planifie.debut_arret) dans ]t ; t+48h]",
        "grain": "une ligne = une machine x une heure pleine UTC (predicted_at)",
        "silver": run,
        "code_gold_sha256": source_sha256(),
        "parametres": result.params,
        "partitions": {
            p: {"lignes": int(r.lignes), "du": r.du.isoformat(), "au": r.au.isoformat(),
                "labels_1": int(r.labels_1), "labels_0": int(r.labels_0), "signification": C.PARTITION_MEANING[p]}
            for p, r in table.iterrows()
        },
        "colonnes_cles": C.KEYS,
        "colonnes_appui": C.CONTEXT_COLUMNS,
        "colonnes_variables": feature_columns(result.labeled),
        "jeux_de_variables": feature_sets or {},
        "colonnes_exclues": [
            "operator_id / nom / badge (identite de l'operateur)", "shift (derive de l'heure, equipe)",
            "comment (texte libre)", "incident_id (tracabilite)", "colonnes de provenance Silver",
            "toute variable calendaire (heure, jour) : elle reconstruirait l'equipe",
        ],
        "types": {c: str(t) for c, t in result.labeled.dtypes.items()},
        "constats": constats or {},
        "protocole_evaluation": C.EVALUATION_PROTOCOL,
        "limites": C.LIMITS,
        "questions_ouvertes": C.OPEN_QUESTIONS,
        "changelog": C.CHANGELOG,
    }


def write_parquet(df: pd.DataFrame, path) -> None:
    df.to_parquet(path, engine="pyarrow", index=False, compression="zstd")
