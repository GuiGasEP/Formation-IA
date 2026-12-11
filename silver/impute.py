"""Temps B : imputation CAUSALE (dernière valeur connue antérieure), écrite dans `silver.measurement_estimate`.

Décisions métier :
- Q11 : une absence de mesure vient d'un capteur défaillant ; on la remplit par le plus proche voisin ANTÉRIEUR
  (même machine, même variable) ;
- Q15 : aucun plafond de durée du report (l'âge reste enregistré dans `gap_hours`) ;
- arrêt machine (15 h 50) : une machine est supposée à l'arrêt quand elle est en maintenance OU que sa production
  est à 0. Une mesure absente pendant un arrêt est « sans objet » : elle n'est pas estimée.

Garanties :
- `silver.telemetry` n'est jamais modifiée : la valeur d'origine reste NULL, l'estimation vit à côté, avec sa
  source (`source_telemetry_id`), son ancienneté (`gap_hours`), `was_missing` et la version de la règle ;
- strictement causal : seules des observations PLUS ANCIENNES sont utilisées (aucune fuite du futur) ;
- une estimation n'est jamais reportée à son tour : la source est toujours une mesure réellement observée ;
- chaque absence laissée vide est inscrite dans `silver.imputation_skip` avec sa raison.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from silver import models as M
from silver.build import BuildError, RunLog, _insert
from silver.contract import Rules, load_rules

LOCF = "locf_v2"
RULE_METHOD = "R27-IMPUTE-LOCF"
RULE_CAP = "R28-IMPUTE-MAX-GAP"
RULE_STOP = "R29-IMPUTE-SKIP-STOPPED"
RULE_BREAK = "R30-IMPUTE-BREAK-ON-STOP"

# Raisons pour lesquelles une absence n'est pas estimée -> règle qui l'explique.
SKIP_RULE = {
    "ARRET_MAINTENANCE": RULE_STOP,
    "ARRET_PRODUCTION_NULLE": RULE_STOP,
    "RUPTURE_APRES_ARRET": RULE_BREAK,
    "AUCUN_ANTECEDENT": RULE_METHOD,
    "AU_DELA_DU_PLAFOND": RULE_CAP,
}


def plan_locf(
    telemetry: pd.DataFrame, variable: str, max_gap_hours: float | None = None, break_on_stop: bool = True
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Fonction PURE : estimations et absences laissées vides pour une variable, sans accès base.

    `telemetry` : telemetry_id, machine_code, observed_at (avec fuseau), `variable`, et facultativement
    `stop_reason` (None si la machine tourne, sinon ARRET_MAINTENANCE ou ARRET_PRODUCTION_NULLE).
    `max_gap_hours=None` : aucun plafond. Renvoie (estimations, absences non estimées, compteurs).
    """
    d = telemetry.sort_values(["machine_code", "observed_at", "telemetry_id"], kind="stable").reset_index(drop=True)
    if d.duplicated(["machine_code", "observed_at"]).any():
        raise BuildError("plusieurs relevés à même (machine, heure) : appliquer d'abord la règle de déduplication (Q1).")
    stop_reason = d["stop_reason"] if "stop_reason" in d else pd.Series([None] * len(d), index=d.index, dtype=object)
    stopped = stop_reason.notna()

    known = d[variable].notna()
    machine = d["machine_code"]
    last_ts = d["observed_at"].where(known).groupby(machine).ffill()
    last_id = d["telemetry_id"].where(known).groupby(machine).ffill()
    last_val = d[variable].where(known).groupby(machine).ffill()
    last_stop_ts = d["observed_at"].where(stopped).groupby(machine).ffill()
    age_h = (d["observed_at"] - last_ts).dt.total_seconds() / 3600

    missing = ~known
    skip_stop = missing & stopped
    candidate = missing & ~stopped
    no_prior = candidate & last_ts.isna()
    has_prior = candidate & last_ts.notna()
    # Un arrêt a eu lieu depuis la dernière mesure : la machine a changé de régime, on ne reporte pas.
    rupture = has_prior & last_stop_ts.notna() & (last_ts <= last_stop_ts) if break_on_stop else has_prior & False
    too_old = has_prior & ~rupture & (age_h > max_gap_hours) if max_gap_hours is not None else has_prior & False
    fill = has_prior & ~rupture & ~too_old

    estimates = pd.DataFrame({
        "telemetry_id": d.loc[fill, "telemetry_id"].astype(int).to_numpy(),
        "variable": variable,
        "estimated_value": last_val[fill].to_numpy(),
        "source_telemetry_id": last_id[fill].astype(int).to_numpy(),
        "gap_hours": age_h[fill].round(2).to_numpy(),
    })
    estimates["evidence"] = [
        f"dernière valeur observée de {variable} sur {m} le {ts:%Y-%m-%d %H:%M} UTC "
        f"(telemetry_id {sid}), reportée de {gap:g} h"
        for m, ts, sid, gap in zip(d.loc[fill, "machine_code"], last_ts[fill], estimates["source_telemetry_id"], estimates["gap_hours"])
    ]

    parts = []
    for mask, reason, why in (
        (skip_stop, None, None),
        (rupture, "RUPTURE_APRES_ARRET", None),
        (no_prior, "AUCUN_ANTECEDENT", "aucune mesure antérieure pour cette machine"),
        (too_old, "AU_DELA_DU_PLAFOND", f"dernière mesure à plus de {max_gap_hours} h"),
    ):
        if not mask.any():
            continue
        part = pd.DataFrame({"telemetry_id": d.loc[mask, "telemetry_id"].astype(int).to_numpy(), "variable": variable})
        if reason is None:  # arrêt machine : la raison dépend de la ligne
            part["reason"] = stop_reason[mask].to_numpy()
            part["evidence"] = [
                f"machine à l'arrêt ({'en maintenance' if r == 'ARRET_MAINTENANCE' else 'production à 0'}) : "
                "mesure sans objet, non estimée" for r in part["reason"]
            ]
        else:
            part["reason"] = reason
            part["evidence"] = (
                [f"un arrêt a eu lieu depuis la dernière mesure ({ts:%Y-%m-%d %H:%M} UTC) : non reportée" for ts in last_ts[mask]]
                if reason == "RUPTURE_APRES_ARRET" else why
            )
        parts.append(part)
    skipped = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["telemetry_id", "variable", "reason", "evidence"])

    stats = {
        "missing": int(missing.sum()),
        "estimated": int(fill.sum()),
        "skipped": skipped["reason"].value_counts().to_dict(),
        "max_gap_used_h": float(age_h[fill].max()) if fill.any() else 0.0,
    }
    return estimates, skipped, stats


def _stop_reason_sql(cfg: dict) -> str:
    """Expression SQL de l'état d'arrêt, d'après `imputation.machine_stopped` de rules.yml."""
    cases = []
    if cfg.get("in_maintenance"):
        cases.append(
            "WHEN EXISTS (SELECT 1 FROM silver.maintenance AS m WHERE m.machine_code = t.machine_code "
            "AND t.observed_at >= m.maintenance_at "
            "AND t.observed_at < m.maintenance_at + make_interval(secs => (m.duration_hours * 3600)::float8)) "
            "THEN 'ARRET_MAINTENANCE'"
        )
    if cfg.get("zero_production"):
        cases.append("WHEN t.pieces_produced = 0 THEN 'ARRET_PRODUCTION_NULLE'")
    return f"CASE {' '.join(cases)} END" if cases else "NULL"


def apply(engine: Engine, run_id, rules: Rules | None = None) -> dict:
    """Calcule et écrit les estimations de la construction `run_id` (remplace celles d'une exécution précédente)."""
    rules = rules or load_rules()
    cfg = rules.imputation
    if cfg["method"] != LOCF:
        raise BuildError(f"méthode d'imputation non implémentée : {cfg['method']!r}")
    variables: dict[str, dict] = cfg["variables"]
    stop_cfg = cfg.get("machine_stopped", {})
    break_on_stop = bool(stop_cfg.get("break_continuity", False))
    decided_at = datetime.now(timezone.utc)
    log = RunLog(rules)
    report: dict[str, dict] = {}

    with engine.begin() as conn:
        if not conn.execute(text("SELECT count(*) FROM silver.telemetry")).scalar_one():
            raise BuildError("silver.telemetry est vide : construire le Silver avant l'imputation.")
        telemetry = pd.read_sql(
            text(f"SELECT t.telemetry_id, t.machine_code, t.observed_at, {', '.join('t.' + v for v in variables)}, "
                 f"{_stop_reason_sql(stop_cfg)} AS stop_reason FROM silver.v_telemetry_publiee AS t"),
            conn, coerce_float=False,  # Decimal exact : une estimation reprend la valeur source au millième près
        )
        for table in ("measurement_estimate", "imputation_skip", "imputation_decision"):
            conn.execute(text(f"DELETE FROM silver.{table}"))
        conn.execute(text("DELETE FROM silver.transformation_log WHERE silver_run_id = :r AND rule_id = ANY(:ids)"),
                     {"r": run_id, "ids": [RULE_METHOD, RULE_CAP, RULE_STOP, RULE_BREAK]})

        decisions = pd.DataFrame([{
            "variable": var, "usage": cfg["usage"], "method": cfg["method"],
            "max_gap_hours": p.get("max_gap_hours"),
            "rule_id": RULE_METHOD, "rule_version": rules.rule(RULE_METHOD).version, "source_question": cfg["source_question"],
            "method_status": rules.rule(RULE_METHOD).validation, "max_gap_status": rules.rule(RULE_CAP).validation,
            "decided_at": decided_at, "silver_run_id": run_id,
        } for var, p in variables.items()])
        _insert(conn, M.ImputationDecision, decisions)

        for var, p in variables.items():
            cap = p.get("max_gap_hours")
            estimates, skipped, stats = plan_locf(telemetry, var, None if cap is None else float(cap), break_on_stop)
            by_reason = stats["skipped"]
            first = estimates.iloc[0] if len(estimates) else None
            unfilled = sum(by_reason.get(r, 0) for r in ("AUCUN_ANTECEDENT", "AU_DELA_DU_PLAFOND"))
            stopped_n = by_reason.get("ARRET_MAINTENANCE", 0) + by_reason.get("ARRET_PRODUCTION_NULLE", 0)
            log.add(
                RULE_METHOD, silver_table="measurement_estimate", column=var,
                rows_in=stats["missing"], rows_changed=stats["estimated"], rows_failed=unfilled,
                before=None if first is None else "NULL (capteur défaillant)",
                after=None if first is None else f"{first['estimated_value']} (dernière valeur observée, {first['gap_hours']:g} h plus tôt)",
                note=f"{stats['estimated']} estimées sur {stats['missing']} absentes ; {stopped_n} pendant un arrêt (non estimées), "
                     f"{by_reason.get('RUPTURE_APRES_ARRET', 0)} après un arrêt, {unfilled} sans antécédent ; "
                     "valeur d'origine toujours NULL dans silver.telemetry",
            )
            log.add(RULE_CAP, silver_table="measurement_estimate", column=var, rows_in=stats["estimated"],
                    note=("aucun plafond de durée (Q15) ; " if cap is None else f"plafond {cap} h ; ")
                         + f"plus longue durée reportée : {stats['max_gap_used_h']:g} h")
            log.add(RULE_STOP, silver_table="imputation_skip", column=var, rows_in=stats["missing"], rows_flagged=stopped_n,
                    note=f"{by_reason.get('ARRET_MAINTENANCE', 0)} en maintenance, {by_reason.get('ARRET_PRODUCTION_NULLE', 0)} production à 0")
            log.add(RULE_BREAK, silver_table="imputation_skip", column=var, rows_in=stats["missing"],
                    rows_flagged=by_reason.get("RUPTURE_APRES_ARRET", 0),
                    note="continuité rompue par un arrêt depuis la dernière mesure" if break_on_stop else "règle désactivée")

            estimates = estimates.assign(
                method=cfg["method"], rule_id=RULE_METHOD, rule_version=rules.rule(RULE_METHOD).version,
                was_missing=True, decided_at=decided_at, silver_run_id=run_id,
            )
            _insert(conn, M.MeasurementEstimate, estimates)
            if len(skipped):
                skipped = skipped.assign(
                    rule_id=skipped["reason"].map(SKIP_RULE),
                    rule_version=skipped["reason"].map(lambda r: rules.rule(SKIP_RULE[r]).version),
                    decided_at=decided_at, silver_run_id=run_id,
                )
                _insert(conn, M.ImputationSkip, skipped)
            report[var] = {"missing": stats["missing"], "estimated": stats["estimated"], **by_reason,
                           "max_gap_used_h": stats["max_gap_used_h"]}

        _insert(conn, M.TransformationLog, pd.DataFrame(log.entries).assign(silver_run_id=run_id))
        summary = json.loads(conn.execute(text("SELECT summary FROM silver.run WHERE silver_run_id = :r"), {"r": run_id}).scalar_one() or "{}")
        summary["imputation"] = report
        conn.execute(text("UPDATE silver.run SET summary = :s WHERE silver_run_id = :r"), {"s": json.dumps(summary), "r": run_id})
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Temps B : estime les mesures absentes de la construction Silver courante.")
    parser.parse_args(argv)
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    with engine.connect() as conn:
        run_id = conn.execute(text("SELECT silver_run_id FROM silver.run WHERE status = 'SUCCEEDED' ORDER BY started_at DESC LIMIT 1")).scalar()
    if run_id is None:
        print("ARRET : aucune construction Silver réussie.")
        return 1
    print(apply(engine, run_id))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
