"""Construction du Silver depuis le Bronze : lecture, vérification, transformation, chargement, bilan.

Le notebook `Silver.ipynb` et la CLI (`python -m silver.build`) appellent les MÊMES fonctions :
    check_batches -> read_bronze -> verify_checksums -> transform -> load -> reconcile

Garanties :
- chaque ligne Bronze lue se retrouve, une fois, dans une table `*_source` (liée au Silver) OU dans
  `silver.quarantine` ; l'écart est vérifié par `reconcile` ;
- aucune ligne n'est supprimée sans une ligne dans `silver.dedup_log` (copies, conflits) ou `silver.quarantine` ;
- aucune imputation : un NULL Silver est expliqué dans `silver.missing_value` ;
- tout est rejouable : une reconstruction remplace le contenu Silver (jamais le Bronze).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable

import pandas as pd
from sqlalchemy import bindparam, create_engine, text
from sqlalchemy.engine import Engine

from bronze.contract import SOURCES
from bronze.infer import checksum_row
from silver import models as M
from silver import rules as R
from silver.contract import (
    ADMISSIBLE_STATUS,
    ARTIFACTS_DIR,
    CAUSE_EMPTY,
    CAUSE_FAILED,
    CAUSE_ORPHAN,
    CAUSE_SQL_NULL,
    DECISION_CONSOLIDATED,
    DECISION_COPY,
    DECISION_PENDING,
    DECISION_SUPERSEDED,
    LOAD_CHUNK,
    PARTIAL_STATUS,
    Rules,
    code_version,
    load_rules,
)

MEASURES = ("temperature_c", "pressure_bar", "voltage_mean_v", "rotation_mean_rpm")
TYPE_FLAGS = (
    "type_surchauffe", "type_baisse_pression", "type_vibration", "type_bruit_mecanique",
    "type_surconsommation", "type_blocage_mecanique", "type_alarme_capteur", "type_arret_urgence",
    "type_defaut_qualite",
)
CAUSE_OF = {R.EMPTY: CAUSE_EMPTY, R.SQL_NULL: CAUSE_SQL_NULL, R.FAILED: CAUSE_FAILED}
ENTITY_PK = {"machine": "machine_code", "telemetry": "telemetry_id", "incident": "incident_id", "maintenance": "maintenance_id"}


class BuildError(RuntimeError):
    """Arrêt volontaire : une décision humaine est nécessaire avant de continuer."""


# ============================================================================== lots Bronze
def list_batches(engine: Engine) -> pd.DataFrame:
    """Tous les lots Bronze avec leur statut et leurs volumes par table."""
    sql = """
        SELECT b.batch_id, b.datetime AS started_at, b.status,
               (SELECT count(*) FROM bronze.telemetry t WHERE t.batch_id = b.batch_id) AS telemetry,
               (SELECT count(*) FROM bronze.releves_incidents i WHERE i.batch_id = b.batch_id) AS releves_incidents,
               (SELECT count(*) FROM bronze.machine m WHERE m.batch_id = b.batch_id) AS machine,
               (SELECT count(*) FROM bronze.maintenance x WHERE x.batch_id = b.batch_id) AS maintenance
        FROM bronze.ingestion_batch b ORDER BY b.datetime
    """
    with engine.connect() as conn:
        return pd.read_sql(text(sql), conn)


def check_batches(engine: Engine, batch_ids: list[uuid.UUID], allow_partial: bool = False) -> pd.DataFrame:
    """Refuse un lot absent, FAILED, ou PARTIAL sans décision explicite. Renvoie les lots dans l'ordre d'ingestion."""
    known = list_batches(engine).set_index("batch_id")
    missing = [b for b in batch_ids if b not in known.index]
    if missing:
        raise BuildError(f"lot(s) Bronze inconnu(s) : {missing}")
    chosen = known.loc[batch_ids].sort_values("started_at")
    for batch_id, row in chosen.iterrows():
        if row["status"] == ADMISSIBLE_STATUS:
            continue
        if row["status"] == PARTIAL_STATUS and allow_partial:
            continue
        raise BuildError(
            f"lot {batch_id} au statut {row['status']} : non admissible "
            f"({'PARTIAL demande une décision : --allow-partial' if row['status'] == PARTIAL_STATUS else 'refusé'})"
        )
    return chosen.reset_index()


def read_bronze(engine: Engine, batch_ids: list[uuid.UUID], allow_partial: bool = False) -> dict[str, pd.DataFrame]:
    """Lit les colonnes SOURCE (texte, sans les types inférés) des lots choisis. NULL SQL -> None, '' reste ''."""
    ordered = check_batches(engine, batch_ids, allow_partial)["batch_id"].tolist()
    rank = {b: i for i, b in enumerate(ordered)}
    out: dict[str, pd.DataFrame] = {}
    with engine.connect() as conn:
        for table, spec in SOURCES.items():
            cols = ", ".join(spec.fields)
            sql = text(
                f"SELECT batch_id, source_record_index, row_checksum, {cols} FROM bronze.{table} "
                "WHERE batch_id IN :ids ORDER BY batch_id, source_record_index"
            ).bindparams(bindparam("ids", expanding=True))
            df = pd.read_sql(sql, conn, params={"ids": ordered})
            df = df.astype(object).where(df.notna(), None)
            df["batch_rank"] = df["batch_id"].map(rank).astype(int)
            out[table] = df
    return out


def verify_checksums(bronze: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Recalcule le SHA-256 des valeurs source (règle json-values-v1) et le compare à `row_checksum`."""
    rows = []
    for table, df in bronze.items():
        fields = SOURCES[table].fields
        recomputed = [checksum_row(list(vals)) for vals in zip(*(df[f] for f in fields))]
        mismatch = int((pd.Series(recomputed, index=df.index) != df["row_checksum"]).sum())
        rows.append({"table": table, "rows": len(df), "checksum_mismatch": mismatch})
    return pd.DataFrame(rows)


# ============================================================================== journal et conteneurs
class RunLog:
    """Accumule les lignes de `silver.transformation_log` ; justification et validation viennent de rules.yml."""

    def __init__(self, rules: Rules) -> None:
        self.rules = rules
        self.entries: list[dict] = []

    def add(
        self,
        rule_id: str,
        *,
        bronze_table: str | None = None,
        silver_table: str | None = None,
        column: str | None = None,
        rows_in: int = 0,
        rows_changed: int = 0,
        rows_failed: int = 0,
        rows_flagged: int = 0,
        before: object = None,
        after: object = None,
        note: str | None = None,
    ) -> None:
        rule = self.rules.rule(rule_id)
        self.entries.append(
            {
                "rule_id": rule.id,
                "rule_version": rule.version,
                "kind": rule.kind,
                "bronze_table": bronze_table,
                "silver_table": silver_table,
                "column_name": column,
                "rows_in": int(rows_in),
                "rows_changed": int(rows_changed),
                "rows_failed": int(rows_failed),
                "rows_flagged": int(rows_flagged),
                "example_before": None if before is None else str(before),
                "example_after": None if after is None else str(after),
                "justification": rule.justification + (f" || {note}" if note else ""),
                "business_validation": rule.validation,
            }
        )


@dataclass
class SilverFrames:
    """Résultat de `transform` : tout ce qui sera chargé, rien n'est encore écrit en base."""

    reference: dict[str, pd.DataFrame]
    entities: dict[str, pd.DataFrame]
    sources: dict[str, pd.DataFrame]
    dedup_log: pd.DataFrame
    missing: pd.DataFrame
    quarantine: pd.DataFrame
    transformation_log: pd.DataFrame
    value_override: pd.DataFrame
    bronze_rows: dict[str, dict]  # entité -> {batch_id: lignes lues}
    policies: dict = field(default_factory=dict)


@dataclass
class _Ctx:
    rules: Rules
    log: RunLog
    salt: str
    dedup: list[pd.DataFrame] = field(default_factory=list)
    missing: list[pd.DataFrame] = field(default_factory=list)
    quarantine: list[pd.DataFrame] = field(default_factory=list)
    overrides: list[pd.DataFrame] = field(default_factory=list)
    sources: dict[str, pd.DataFrame] = field(default_factory=dict)
    bronze_rows: dict[str, dict] = field(default_factory=dict)


# ============================================================================== briques communes
def _prepare(entity: str, df: pd.DataFrame, keys: list[str], ctx: _Ctx, rule_note: str = "") -> tuple[pd.DataFrame, pd.DataFrame]:
    """Trie les lignes Bronze, repère les copies exactes (même row_checksum) et désigne la ligne canonique."""
    df = df.sort_values(["batch_rank", "source_record_index"], kind="stable").reset_index(drop=True)
    df["_key"] = keys
    is_first = ~df.duplicated("row_checksum", keep="first")
    canon_label = pd.Series(df.index[is_first], index=df.loc[is_first, "row_checksum"])
    df["_canon"] = df["row_checksum"].map(canon_label).astype(int)
    canon = df[is_first]
    absorbed = int((~is_first).sum())
    ctx.bronze_rows[entity] = df.groupby("batch_id").size().to_dict()
    ctx.log.add(
        "R18-DEDUP-COPY",
        bronze_table=M.BRONZE_TABLE[entity],
        silver_table=entity,
        rows_in=len(df),
        rows_changed=absorbed,
        before=f"{len(df)} lignes Bronze (lots : {df['batch_id'].nunique()})",
        after=f"{len(canon)} lignes distinctes",
        note=f"{absorbed} lignes absorbées, toutes liées à la ligne retenue dans silver.{entity}_source {rule_note}".strip(),
    )
    return df, canon


def _assert_unique_key(entity: str, canon: pd.DataFrame, label: str) -> None:
    dup = canon[canon["_key"].duplicated(keep=False)]
    if len(dup):
        raise BuildError(
            f"{entity} : {dup['_key'].nunique()} clé(s) {label} avec des valeurs source différentes selon les lots "
            f"(ex. {dup['_key'].iloc[0]!r}). Version à choisir par le métier ; rien n'est chargé."
        )


Spec = tuple  # (source col ou tuple de cols, colonne Silver, fonction, id de règle[, journaliser])


def _convert(
    canon: pd.DataFrame, specs: list[Spec], ctx: _Ctx, *, entity: str
) -> tuple[pd.DataFrame, dict[str, tuple[pd.Series, pd.Series, str]]]:
    """Applique les conversions colonne par colonne, journalise chaque règle, mémorise les résultats."""
    typed = pd.DataFrame(index=canon.index)
    outcomes: dict[str, tuple[pd.Series, pd.Series, str]] = {}
    for spec in specs:
        src, dst, fn, rule_id = spec[:4]
        logged = spec[4] if len(spec) > 4 else True
        if isinstance(src, tuple):
            convs = [fn(*vals) for vals in zip(*(canon[s] for s in src))]
            src_label = "+".join(src)
        else:
            convs = [fn(v) for v in canon[src]]
            src_label = src
        typed[dst] = pd.Series([c.value for c in convs], index=canon.index, dtype=object)
        out = pd.Series([c.outcome for c in convs], index=canon.index)
        reason = pd.Series([c.reason for c in convs], index=canon.index, dtype=object)
        outcomes[dst] = (out, reason, src_label)
        if not logged:
            continue
        n_ok, n_fail = int((out == R.OK).sum()), int((out == R.FAILED).sum())
        n_empty, n_null = int((out == R.EMPTY).sum()), int((out == R.SQL_NULL).sum())
        first = next((i for i, c in enumerate(convs) if c.ok), None)
        before = after = None
        if first is not None and dst not in {"name_pseudo", "badge_pseudo", "comment"}:
            raw = canon[src].iloc[first] if not isinstance(src, tuple) else " ".join(str(canon[s].iloc[first]) for s in src)
            before, after = repr(raw), repr(convs[first].value)
        fail_note = next((c.reason for c in convs if c.outcome == R.FAILED), None)
        # TYPAGE : toute valeur convertie change de type ; NORMALISATION : seules les valeurs réécrites comptent.
        if ctx.rules.rule(rule_id).kind == "NORMALISATION" and not isinstance(src, tuple):
            n_changed = sum(1 for c, raw in zip(convs, canon[src]) if c.ok and c.value != raw)
        else:
            n_changed = n_ok
        ctx.log.add(
            rule_id,
            bronze_table=M.BRONZE_TABLE[entity],
            silver_table=entity,
            column=f"{src_label} -> {dst}",
            rows_in=len(canon),
            rows_changed=n_changed,
            rows_failed=n_fail,
            before=before,
            after=after,
            note=(f"{n_ok} valeurs conformes" + (f" ; premier échec : {fail_note}" if fail_note else "")),
        )
        if n_empty + n_null:
            ctx.log.add(
                "R08-EMPTY-NULL",
                bronze_table=M.BRONZE_TABLE[entity],
                silver_table=entity,
                column=f"{src_label} -> {dst}",
                rows_in=len(canon),
                rows_changed=n_empty + n_null,
                before="''" if n_empty else "NULL SQL",
                after="NULL",
                note=f"{n_empty} champs vides (CSV), {n_null} NULL SQL ; Bronze inchangé",
            )
    return typed, outcomes


def _quarantine_reasons(typed: pd.DataFrame, required: list[str], extra: dict[int, tuple[str, str]] | None = None) -> dict[int, tuple[str, str]]:
    reasons: dict[int, tuple[str, str]] = {}
    for col in required:
        for label in typed.index[typed[col].isna()]:
            reasons.setdefault(label, ("CLE_ILLISIBLE", f"{col} absent ou illisible"))
    for label, value in (extra or {}).items():
        reasons.setdefault(label, value)
    return reasons


def _finalize(
    entity: str,
    df: pd.DataFrame,
    canon: pd.DataFrame,
    pk_by_label: dict[int, object],
    bad: dict[int, tuple[str, str]],
    ctx: _Ctx,
) -> None:
    """Construit lineage (`*_source`), journal des copies absorbées et quarantaine pour une entité."""
    pk_col = ENTITY_PK[entity]
    bad_labels = set(bad)
    in_silver = df[~df["_canon"].isin(bad_labels)].copy()
    in_silver[pk_col] = in_silver["_canon"].map(pk_by_label)
    ctx.sources[entity] = in_silver[["batch_id", "source_record_index", "row_checksum", pk_col]].reset_index(drop=True)

    copies = in_silver[in_silver.index != in_silver["_canon"]]
    if len(copies):
        retained = df.loc[copies["_canon"], ["batch_id", "source_record_index"]].reset_index(drop=True)
        ctx.dedup.append(
            pd.DataFrame(
                {
                    "rule_id": "R18-DEDUP-COPY",
                    "rule_version": ctx.rules.rule("R18-DEDUP-COPY").version,
                    "entity_table": entity,
                    "decision": DECISION_COPY,
                    "group_key": copies["_key"].to_numpy(),
                    "batch_id": copies["batch_id"].to_numpy(),
                    "source_record_index": copies["source_record_index"].to_numpy(),
                    "row_checksum": copies["row_checksum"].to_numpy(),
                    "entity_pk": copies[pk_col].astype(str).to_numpy(),
                    "retained_batch_id": retained["batch_id"].to_numpy(),
                    "retained_source_record_index": retained["source_record_index"].to_numpy(),
                    "justification": (
                        "Copie exacte : même row_checksum (SHA-256 des valeurs source) que la ligne retenue, "
                        "donc même observation livrée dans un autre lot ; une seule ligne Silver, toutes les "
                        "sources restent liées."
                    ),
                }
            )
        )
    if bad_labels:
        rejected = df[df["_canon"].isin(bad_labels)]
        fields = SOURCES[M.BRONZE_TABLE[entity]].fields
        ctx.quarantine.append(
            pd.DataFrame(
                {
                    "entity_table": entity,
                    "batch_id": rejected["batch_id"].to_numpy(),
                    "source_record_index": rejected["source_record_index"].to_numpy(),
                    "row_checksum": rejected["row_checksum"].to_numpy(),
                    "reason": [bad[c][0] for c in rejected["_canon"]],
                    "detail": [bad[c][1] for c in rejected["_canon"]],
                    "source_values": [
                        {f: (None if (v := row[f]) is None else str(v)) for f in fields}
                        for _, row in rejected.iterrows()
                    ],
                }
            )
        )


def _missing_registry(
    entity: str,
    df: pd.DataFrame,
    typed: pd.DataFrame,
    outcomes: dict[str, tuple[pd.Series, pd.Series, str]],
    labels: list[int],
    pk_by_label: dict[int, object],
    columns: list[str],
    ctx: _Ctx,
) -> pd.DataFrame:
    """Un enregistrement par NULL Silver restant : colonne, valeur source, cause, lien Bronze."""
    rows = []
    for dst in columns:
        out, reason, src_label = outcomes[dst]
        null_labels = [lab for lab in labels if pd.isna(typed.at[lab, dst]) and out.at[lab] != R.OK]
        for lab in null_labels:
            src_cols = src_label.split("+")
            raw = df.at[lab, src_cols[0]] if len(src_cols) == 1 else " ".join(str(df.at[lab, s]) for s in src_cols)
            rows.append(
                {
                    "entity_table": entity,
                    "entity_pk": str(pk_by_label[lab]),
                    "column_name": dst,
                    "batch_id": df.at[lab, "batch_id"],
                    "source_record_index": int(df.at[lab, "source_record_index"]),
                    "source_value": raw,
                    "cause": CAUSE_OF[out.at[lab]],
                    "cause_detail": reason.at[lab],
                    "decision_status": "A_CONFIRMER",
                }
            )
    frame = pd.DataFrame(rows, columns=[
        "entity_table", "entity_pk", "column_name", "batch_id", "source_record_index",
        "source_value", "cause", "cause_detail", "decision_status",
    ])
    return frame


# ============================================================================== entités
def _transform_machine(bronze: pd.DataFrame, ctx: _Ctx) -> pd.DataFrame:
    dom = ctx.rules.domains
    df, canon = _prepare("machine", bronze, [(v or "").strip() for v in bronze["machine_code"]], ctx)
    _assert_unique_key("machine", canon, "machine_code")
    specs: list[Spec] = [
        ("machine_code", "machine_code", R.to_identifier, "R10-ID-TEXT"),
        ("commissioning_date", "commissioning_date", R.to_date, "R04-TYPE-DATE"),
        ("max_daily_capacity", "max_daily_capacity", lambda v: R.to_int(v, lo=1), "R02-TYPE-INT"),
        ("max_hourly_capacity_pieces", "max_hourly_capacity_pieces", lambda v: R.to_int(v, lo=1), "R02-TYPE-INT"),
        ("model", "model", lambda v: R.to_category(v, max_len=32), "R11-NORM-CATEGORIES"),
        ("production_line", "production_line", lambda v: R.to_category(v, max_len=16), "R11-NORM-CATEGORIES"),
        ("location", "location", lambda v: R.to_category(v, max_len=16), "R11-NORM-CATEGORIES"),
        ("criticality", "criticality", lambda v: R.to_category(v, dom["criticality"], "upper", 8), "R11-NORM-CATEGORIES"),
    ]
    typed, outcomes = _convert(canon, specs, ctx, entity="machine")
    bad = _quarantine_reasons(typed, ["machine_code"])
    good = [lab for lab in canon.index if lab not in bad]
    pk_by_label = {lab: typed.at[lab, "machine_code"] for lab in good}
    _finalize("machine", df, canon, pk_by_label, bad, ctx)
    ctx.missing.append(_missing_registry("machine", df, typed, outcomes, good, pk_by_label,
                                         [s[1] for s in specs[1:]], ctx))
    return typed.loc[good].reset_index(drop=True)


def _transform_incident(bronze: pd.DataFrame, machines: set[str], ctx: _Ctx) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    rules = ctx.rules
    df, canon = _prepare("incident", bronze, [(v or "").strip() for v in bronze["incident_id"]], ctx)
    _assert_unique_key("incident", canon, "incident_id")
    specs: list[Spec] = [
        ("incident_id", "incident_id", R.to_identifier, "R10-ID-TEXT"),
        ("machine_id", "machine_code", R.to_identifier, "R10-ID-TEXT"),
        (("date", "time"), "occurred_at", lambda d, t: R.combine_date_time(d, t, assume_utc=True), "R06-TIME-INCIDENT"),
        ("severity", "severity", lambda v: R.to_int(v, 1, 5), "R02-TYPE-INT"),
        *[(f, f, R.to_bool01, "R03-TYPE-BOOL") for f in TYPE_FLAGS],
        ("comment", "comment", lambda v: R.to_text(v, 10_000), "R14-COMMENT-ISOLATED"),
        ("operator_name", "name_pseudo", lambda v: _pseudo(v, ctx.salt), "R13-PSEUDONYMIZE"),
        ("operator_badge", "badge_pseudo", lambda v: _pseudo(v, ctx.salt), "R13-PSEUDONYMIZE"),
        ("shift", "_shift", lambda v: R.to_category(v, list(rules.shift_hours), "lower", 16), "R11-NORM-CATEGORIES", False),
    ]
    typed, outcomes = _convert(canon, specs, ctx, entity="incident")

    # R15 : l'équipe est-elle bien fonction de l'heure ? (sinon la colonne ne peut pas être supprimée)
    hour_shift = rules.hour_to_shift()
    expected = typed["occurred_at"].map(lambda t: None if pd.isna(t) else hour_shift[t.hour])
    mismatch = sum(1 for e, s in zip(expected, typed["_shift"]) if e != s or e is None)
    ctx.log.add(
        "R15-DROP-SHIFT", bronze_table="releves_incidents", silver_table="incident", column="shift (non recopiée)",
        rows_in=len(canon), rows_changed=len(canon), rows_flagged=mismatch,
        before="shift='nuit' sur chaque incident", after="dérivé de l'heure via silver.ref_shift_hour",
        note=f"dépendance heure -> équipe vérifiée : {len(canon) - mismatch}/{len(canon)} lignes conformes",
    )
    if mismatch:
        raise BuildError(f"{mismatch} incident(s) dont l'équipe ne correspond pas à l'heure : garder la colonne shift.")

    # R24 : nom -> badge doit être une dépendance fonctionnelle (sinon l'opérateur n'a pas de clé).
    pair = typed[["name_pseudo", "badge_pseudo"]].dropna()
    names_multi_badge = int((pair.groupby("name_pseudo")["badge_pseudo"].nunique() > 1).sum())
    badges_multi_name = int((pair.groupby("badge_pseudo")["name_pseudo"].nunique() > 1).sum())
    ctx.log.add(
        "R24-CHECK-FD", bronze_table="releves_incidents", silver_table="operator", column="nom -> badge",
        rows_in=len(pair), rows_flagged=names_multi_badge,
        note=(f"nom -> badge : {names_multi_badge} violation(s) ; badge -> nom : {badges_multi_name} badge(s) "
              "partagé(s) par plusieurs noms : erreur de saisie ou échange de badges (Q10), donc le badge n'est "
              "PAS une clé d'opérateur"),
    )
    if names_multi_badge:
        raise BuildError("un même opérateur a plusieurs badges : la clé d'opérateur est à redéfinir.")

    # R26 (Q9) : un incident a toujours au moins un type ; on signale ceux qui n'en ont aucun.
    no_type = int((~typed[list(TYPE_FLAGS)].fillna(False).astype(bool).any(axis=1)).sum())
    ctx.log.add("R26-CHECK-INCIDENT-TYPE", bronze_table="releves_incidents", silver_table="incident",
                column="type_* (au moins un à 1)", rows_in=len(typed), rows_flagged=no_type,
                note=f"{no_type} incident(s) sans aucun type ; {len(typed) - no_type} avec au moins un type")

    bad = _quarantine_reasons(
        typed,
        ["incident_id", "machine_code", "occurred_at"],
        {lab: ("ORPHELIN_MACHINE", f"machine {typed.at[lab, 'machine_code']!r} absente du référentiel")
         for lab in typed.index if typed.at[lab, "machine_code"] is not None and typed.at[lab, "machine_code"] not in machines},
    )
    orphans = sum(1 for v in bad.values() if v[0] == "ORPHELIN_MACHINE")
    ctx.log.add("R12-MACHINE-LINK", bronze_table="releves_incidents", silver_table="incident", column="machine_id -> machine_code",
                rows_in=len(canon), rows_changed=len(canon) - len(bad), rows_failed=len(bad), rows_flagged=orphans,
                note=f"{orphans} incident(s) orphelin(s) mis en quarantaine")
    good = [lab for lab in canon.index if lab not in bad]
    pk_by_label = {lab: typed.at[lab, "incident_id"] for lab in good}

    operators = (
        typed.loc[good, ["name_pseudo", "badge_pseudo"]].dropna().drop_duplicates("name_pseudo")
        .sort_values("name_pseudo").reset_index(drop=True)
    )
    operators.insert(0, "operator_id", range(1, len(operators) + 1))
    operator_of = dict(zip(operators["name_pseudo"], operators["operator_id"]))
    typed["operator_id"] = typed["name_pseudo"].map(lambda p: operator_of.get(p) if isinstance(p, str) else None).astype(object)

    incident = typed.loc[good, ["incident_id", "machine_code", "occurred_at", "severity", "operator_id", *TYPE_FLAGS]]
    comments = typed.loc[good, ["incident_id", "comment"]].dropna(subset=["comment"])
    _finalize("incident", df, canon, pk_by_label, bad, ctx)
    registry_cols = ["severity", *TYPE_FLAGS, "comment", "name_pseudo", "badge_pseudo"]
    registry = _missing_registry("incident", df, typed, outcomes, good, pk_by_label, registry_cols, ctx)
    registry["column_name"] = registry["column_name"].replace({"name_pseudo": "operator_name", "badge_pseudo": "operator_badge"})
    registry.loc[registry["column_name"].isin(["operator_name", "operator_badge", "comment"]), "source_value"] = None
    ctx.missing.append(registry)
    return incident.reset_index(drop=True), operators, comments.reset_index(drop=True)


def _pseudo(raw: str | None, salt: str) -> R.Conv:
    base = R.to_identifier(raw, max_len=200)
    return base if not base.ok else R.Conv(R.pseudonymize(base.value, salt), R.OK)


def _transform_maintenance(bronze: pd.DataFrame, machines: set[str], incidents: pd.DataFrame, ctx: _Ctx) -> pd.DataFrame:
    rules = ctx.rules
    df, canon = _prepare("maintenance", bronze, [(v or "").strip() for v in bronze["maintenance_id"]], ctx)
    _assert_unique_key("maintenance", canon, "maintenance_id")
    specs: list[Spec] = [
        ("maintenance_id", "maintenance_id", R.to_int, "R02-TYPE-INT"),
        ("machine_code", "machine_code", R.to_identifier, "R10-ID-TEXT"),
        ("maintenance_at", "maintenance_at", R.to_utc_timestamp, "R07-TIME-UTC"),
        ("maintenance_type", "maintenance_type",
         lambda v: R.to_category(v, rules.domains["maintenance_type"], "lower", 16), "R11-NORM-CATEGORIES"),
        ("action_type", "_action_type", lambda v: R.to_category(v, None, "lower", 32), "R11-NORM-CATEGORIES", False),
        ("component", "component", lambda v: R.to_category(v, max_len=64), "R11-NORM-CATEGORIES"),
        ("description", "description", lambda v: R.to_text(v, 10_000), "R17-KEEP-DESCRIPTION"),
        ("related_incident_id", "related_incident_id", R.to_identifier, "R10-ID-TEXT"),
        ("duration_hours", "duration_hours", lambda v: R.to_decimal(v, scale=2, precision=6), "R01-TYPE-DECIMAL"),
    ]
    typed, outcomes = _convert(canon, specs, ctx, entity="maintenance")

    # R16 / R17 : valeurs dérivées. On ne les supprime que si la dérivation est exacte sur toutes les lignes.
    wanted_action = typed["maintenance_type"].map(rules.maintenance_types)
    bad_action = sum(1 for w, a in zip(wanted_action, typed["_action_type"]) if w != a or w is None or pd.isna(w))
    ctx.log.add("R16-DROP-ACTION-TYPE", bronze_table="maintenance", silver_table="maintenance",
                column="action_type (non recopiée)", rows_in=len(canon), rows_changed=len(canon), rows_flagged=bad_action,
                before="action_type='changement_programme' sur chaque ligne", after="dérivé via silver.ref_maintenance_type",
                note=f"type -> action vérifié : {len(canon) - bad_action}/{len(canon)} lignes conformes")
    if bad_action:
        raise BuildError(f"{bad_action} intervention(s) hors correspondance type/action : garder action_type.")

    # R17 (Q8) : le libellé est saisi à la main, il est CONSERVÉ. On journalise seulement sa conformité au modèle habituel.
    def derive(row: pd.Series) -> str | None:
        tpl = rules.description_templates.get(row["maintenance_type"])
        return None if tpl is None else tpl.format(component=row["component"], related_incident_id=row["related_incident_id"])

    off_model = sum(1 for d, s in zip(typed.apply(derive, axis=1), typed["description"]) if d is None or d != s)
    ctx.log.add("R17-KEEP-DESCRIPTION", bronze_table="maintenance", silver_table="maintenance",
                column="description (conservée)", rows_in=len(canon), rows_flagged=off_model,
                note=f"libellé saisi à la main (Q8), conservé tel quel ; {len(canon) - off_model}/{len(canon)} "
                     "conformes au modèle habituel (information seulement)")

    # R25 (Q3) : le relevé d'incident fait foi pour la machine d'une intervention qui lui est liée.
    incident_machine = dict(zip(incidents["incident_id"], incidents["machine_code"]))
    linked_n, overrides = 0, []
    for lab in typed.index:
        rel = typed.at[lab, "related_incident_id"]
        target = incident_machine.get(rel) if isinstance(rel, str) else None
        if target is None:
            continue
        linked_n += 1
        if typed.at[lab, "machine_code"] != target:
            overrides.append((lab, typed.at[lab, "machine_code"], target, rel))
            typed.at[lab, "machine_code"] = target
    first = overrides[0] if overrides else None
    ctx.log.add(
        "R25-MAINT-MACHINE-FROM-INCIDENT", bronze_table="maintenance", silver_table="maintenance",
        column="machine_code <- incident.machine_code", rows_in=linked_n, rows_changed=len(overrides),
        before=None if first is None else f"{first[1]} (relevé de maintenance)",
        after=None if first is None else f"{first[2]} (machine de {first[3]})",
        note=f"{len(overrides)}/{linked_n} interventions liées corrigées ; détail ligne à ligne dans silver.value_override",
    )
    bad = _quarantine_reasons(
        typed,
        ["maintenance_id", "machine_code", "maintenance_at", "maintenance_type"],
        {lab: ("ORPHELIN_MACHINE", f"machine {typed.at[lab, 'machine_code']!r} absente du référentiel")
         for lab in typed.index if typed.at[lab, "machine_code"] is not None and typed.at[lab, "machine_code"] not in machines},
    )
    good = [lab for lab in canon.index if lab not in bad]
    pk_by_label = {lab: typed.at[lab, "maintenance_id"] for lab in good}

    # Lien facultatif vers un incident : FK posée seulement si la cible existe (sinon NULL + trace).
    known_incidents = set(incidents["incident_id"])
    orphan_labels = [lab for lab in good if typed.at[lab, "related_incident_id"] is not None
                     and typed.at[lab, "related_incident_id"] not in known_incidents]
    ctx.log.add("R12-MACHINE-LINK", bronze_table="maintenance", silver_table="maintenance",
                column="related_incident_id -> incident.incident_id", rows_in=int(typed.loc[good, "related_incident_id"].notna().sum()),
                rows_failed=len(orphan_labels), note=f"{len(orphan_labels)} lien(s) orphelin(s) remis à NULL (valeur source tracée)")
    for lab in orphan_labels:
        outcomes["related_incident_id"][0].at[lab] = R.FAILED
        outcomes["related_incident_id"][1].at[lab] = f"incident {typed.at[lab, 'related_incident_id']!r} inconnu"
        typed.at[lab, "related_incident_id"] = None

    registry = _missing_registry("maintenance", df, typed, outcomes, good, pk_by_label,
                                 ["component", "description", "related_incident_id", "duration_hours"], ctx)
    registry.loc[
        (registry["cause"] == CAUSE_FAILED) & registry["cause_detail"].astype(str).str.contains("inconnu"), "cause"
    ] = CAUSE_ORPHAN
    type_of = dict(zip(typed["maintenance_id"].astype(str), typed["maintenance_type"]))
    is_pro = registry["entity_pk"].map(lambda k: type_of.get(k) == "proactive").astype(bool)
    structural = (registry["column_name"] == "related_incident_id") & (registry["cause"] == CAUSE_SQL_NULL) & is_pro
    registry.loc[structural, "decision_status"] = "EXPLIQUE_PAR_REGLE"
    registry.loc[structural, "cause_detail"] = "absence structurelle : intervention proactive, pas d'incident associé"
    ctx.missing.append(registry)
    _finalize("maintenance", df, canon, pk_by_label, bad, ctx)

    # Détail ligne à ligne des machines remplacées (valeur source -> valeur Silver, lien Bronze).
    kept_overrides = [(lab, old, new, rel) for lab, old, new, rel in overrides if lab in pk_by_label]
    if kept_overrides:
        rule = rules.rule("R25-MAINT-MACHINE-FROM-INCIDENT")
        ctx.overrides.append(pd.DataFrame({
            "rule_id": rule.id, "rule_version": rule.version, "entity_table": "maintenance",
            "entity_pk": [str(pk_by_label[lab]) for lab, *_ in kept_overrides],
            "column_name": "machine_code",
            "source_value": [old for _, old, _, _ in kept_overrides],
            "silver_value": [new for _, _, new, _ in kept_overrides],
            "batch_id": [df.at[lab, "batch_id"] for lab, *_ in kept_overrides],
            "source_record_index": [int(df.at[lab, "source_record_index"]) for lab, *_ in kept_overrides],
            "justification": [
                f"Source de vérité = relevé d'incident (Q3) : l'incident {rel} concerne {new}, "
                f"la ligne de maintenance indiquait {old}." for _, old, new, rel in kept_overrides
            ],
        }))
    return typed.loc[good, ["maintenance_id", "machine_code", "maintenance_at", "maintenance_type",
                            "component", "description", "related_incident_id", "duration_hours"]].reset_index(drop=True)


def _transform_telemetry(bronze: pd.DataFrame, machines: dict[str, int | None], ctx: _Ctx) -> pd.DataFrame:
    rules = ctx.rules
    policy = rules.policies["near_duplicate_telemetry"]
    if policy not in {"pending", "mean_v1", "keep_last_v1", "keep_last_non_null_v1"}:
        raise BuildError(f"politique near_duplicate_telemetry inconnue : {policy!r}")
    keys = [f"{(m or '').strip()}|{(t or '').strip()}" for m, t in zip(bronze["machine_id"], bronze["timestamp"])]
    df, canon = _prepare("telemetry", bronze, keys, ctx, rule_note="(clé machine|heure)")
    specs: list[Spec] = [
        ("machine_id", "machine_code", R.to_identifier, "R10-ID-TEXT"),
        ("timestamp", "observed_at", lambda v: R.to_utc_timestamp(v, assume_utc=True), "R05-TIME-UTC"),
        *[(m, m, R.to_decimal, "R01-TYPE-DECIMAL") for m in MEASURES],
        ("pieces_produced", "pieces_produced", R.to_int, "R02-TYPE-INT"),
    ]
    typed, outcomes = _convert(canon, specs, ctx, entity="telemetry")

    bad = _quarantine_reasons(
        typed,
        ["machine_code", "observed_at"],
        {lab: ("ORPHELIN_MACHINE", f"machine {typed.at[lab, 'machine_code']!r} absente du référentiel")
         for lab in typed.index if typed.at[lab, "machine_code"] is not None and typed.at[lab, "machine_code"] not in machines},
    )
    orphans = sum(1 for v in bad.values() if v[0] == "ORPHELIN_MACHINE")
    ctx.log.add("R12-MACHINE-LINK", bronze_table="telemetry", silver_table="telemetry", column="machine_id -> machine_code",
                rows_in=len(canon), rows_changed=len(canon) - len(bad), rows_failed=len(bad), rows_flagged=orphans,
                note=f"{orphans} relevé(s) orphelin(s) mis en quarantaine ; aucune ligne perdue par JOIN")
    good = [lab for lab in canon.index if lab not in bad]

    # R19 : même (machine, heure) mais valeurs différentes (les copies exactes sont déjà fusionnées).
    near_rule = {"pending": "R19-DEDUP-NEAR", "mean_v1": "R19b-CONSOLIDATE-MEAN", "keep_last_v1": "R19c-KEEP-LAST",
                 "keep_last_non_null_v1": "R19c-KEEP-LAST"}[policy]
    keep_last = policy in {"keep_last_v1", "keep_last_non_null_v1"}
    ok = typed.loc[good]
    group_id = ok.groupby(["machine_code", "observed_at"], sort=False).ngroup()
    sizes = group_id.map(group_id.value_counts())
    members = ok.index[sizes > 1]
    groups: dict[int, list[int]] = {}
    for lab in members:  # étiquettes croissantes = ordre de réception (lot puis position dans le fichier)
        groups.setdefault(int(group_id.at[lab]), []).append(lab)
    pending_rows = len(members)
    value_cols = [*MEASURES, "pieces_produced"]
    # Cellules où la dernière ligne reçue est vide alors qu'une ligne reçue avant elle avait une valeur.
    fills: list[tuple[int, str, int]] = []  # (ligne retenue, colonne, ligne d'où vient la valeur)
    for labels in groups.values():
        for col in value_cols:
            if typed.at[labels[-1], col] is None:
                source = next((lab for lab in reversed(labels[:-1]) if typed.at[lab, col] is not None), None)
                if source is not None:
                    fills.append((labels[-1], col, source))
    lost = len(fills)
    after_text = {
        "pending": "EN_ATTENTE (toutes les lignes chargées)",
        "mean_v1": f"{len(groups)} lignes consolidées (moyenne)",
        "keep_last_v1": f"{len(groups)} lignes retenues (la dernière reçue) ; {pending_rows - len(groups)} lignes remplacées",
        "keep_last_non_null_v1": f"{len(groups)} lignes retenues (la dernière reçue, cellules vides complétées) ; "
                                 f"{pending_rows - len(groups)} lignes remplacées",
    }[policy]
    ctx.log.add(
        near_rule, bronze_table="telemetry", silver_table="telemetry", column="(machine_code, observed_at)",
        rows_in=len(good), rows_changed=0 if policy == "pending" else pending_rows - len(groups), rows_flagged=pending_rows,
        before=f"{len(groups)} groupes de {pending_rows} lignes à même (machine, heure) et valeurs différentes",
        after=after_text,
        note=(f"politique appliquée : {policy} ; répartition {dict(sorted(Counter(len(g) for g in groups.values()).items()))}"
              + (f" ; {lost} cellule(s) où la ligne retenue est vide alors qu'une ligne reçue avant avait une valeur"
                 + (" : complétées par la dernière valeur non vide (détail dans silver.value_override)"
                    if policy == "keep_last_non_null_v1" else " : laissées vides")
                 if keep_last else "")),
    )

    kept = list(good)
    merged_into: dict[int, int] = {}
    if keep_last:
        for labels in groups.values():
            for lab in labels[:-1]:
                merged_into[lab] = labels[-1]
        kept = [lab for lab in good if lab not in merged_into]
        if policy == "keep_last_non_null_v1":
            for target, col, source in fills:
                typed.at[target, col] = typed.at[source, col]
    elif policy == "mean_v1" and groups:
        ctx.log.add("R19b-CONSOLIDATE-MEAN", bronze_table="telemetry", silver_table="telemetry",
                    rows_in=pending_rows, rows_changed=pending_rows - len(groups))
        for labels in groups.values():
            first, rest = labels[0], labels[1:]
            for col in MEASURES:
                vals = [typed.at[lab, col] for lab in labels if typed.at[lab, col] is not None]
                typed.at[first, col] = (sum(vals) / len(vals)).quantize(Decimal("0.001")) if vals else None
            pieces = {typed.at[lab, "pieces_produced"] for lab in labels if typed.at[lab, "pieces_produced"] is not None}
            if len(pieces) > 1:
                raise BuildError(f"pieces_produced diffère dans un groupe ({sorted(pieces)}) : consolidation refusée.")
            typed.at[first, "pieces_produced"] = next(iter(pieces)) if pieces else None
            for lab in rest:
                merged_into[lab] = first
        kept = [lab for lab in good if lab not in merged_into]

    pk_by_label = {lab: i for i, lab in enumerate(kept, start=1)}
    for lab, first in merged_into.items():
        pk_by_label[lab] = pk_by_label[first]

    decision = {"pending": DECISION_PENDING, "mean_v1": DECISION_CONSOLIDATED, "keep_last_v1": DECISION_SUPERSEDED,
                "keep_last_non_null_v1": DECISION_SUPERSEDED}[policy]
    near_rows = []
    for gid, labels in groups.items():
        key = df.at[labels[0], "_key"]
        logged = labels[:-1] if keep_last else labels  # la ligne retenue n'est pas « remplacée »
        for lab in logged:
            retained = merged_into.get(lab, lab)
            near_rows.append({
                "rule_id": near_rule,
                "rule_version": rules.rule(near_rule).version,
                "entity_table": "telemetry",
                "decision": decision,
                "group_key": key,
                "batch_id": df.at[lab, "batch_id"],
                "source_record_index": int(df.at[lab, "source_record_index"]),
                "row_checksum": df.at[lab, "row_checksum"],
                "entity_pk": str(pk_by_label[lab]),
                "retained_batch_id": None if policy == "pending" else df.at[retained, "batch_id"],
                "retained_source_record_index": None if policy == "pending" else int(df.at[retained, "source_record_index"]),
                "justification": {
                    "pending": (f"Conflit : {len(labels)} lignes à même (machine, heure) mais valeurs différentes ; ni copie "
                                "exacte ni doublon prouvé. Conservée, exclue de la vue publiée, en attente du métier."),
                    "mean_v1": (f"Consolidée par moyenne des valeurs présentes ({len(labels)} lignes sources liées à la "
                                "même ligne Silver)."),
                    "keep_last_v1": (f"Remplacée par la dernière ligne reçue du groupe ({len(labels)} lignes à même (machine, "
                                     "heure), valeurs différentes) : décision métier Q1. Reste liée à la ligne retenue "
                                     "dans silver.telemetry_source."),
                    "keep_last_non_null_v1": (f"Remplacée par la dernière ligne reçue du groupe ({len(labels)} lignes à même "
                                              "(machine, heure), valeurs différentes) : décision métier Q1. Reste liée à la "
                                              "ligne retenue dans silver.telemetry_source ; ses valeurs ne sont reprises que "
                                              "si la ligne retenue est vide (silver.value_override)."),
                }[policy],
            })
    if near_rows:
        ctx.dedup.append(pd.DataFrame(near_rows))

    # Cellules complétées par la dernière valeur non vide : valeur source (vide) -> valeur Silver, avec la ligne d'origine.
    if policy == "keep_last_non_null_v1" and fills:
        rule = rules.rule("R19c-KEEP-LAST")
        ctx.overrides.append(pd.DataFrame({
            "rule_id": rule.id, "rule_version": rule.version, "entity_table": "telemetry",
            "entity_pk": [str(pk_by_label[t]) for t, _, _ in fills],
            "column_name": [c for _, c, _ in fills],
            "source_value": [df.at[t, c] for t, c, _ in fills],
            "silver_value": [str(typed.at[t, c]) for t, c, _ in fills],
            "batch_id": [df.at[t, "batch_id"] for t, _, _ in fills],
            "source_record_index": [int(df.at[t, "source_record_index"]) for t, _, _ in fills],
            "justification": [
                f"Dernière valeur non vide (Q1) : la ligne retenue est vide, la valeur vient de la ligne "
                f"{df.at[s, 'batch_id']!s:.8}/{int(df.at[s, 'source_record_index'])} reçue avant elle."
                for _, _, s in fills
            ],
        }))

    registry = _missing_registry("telemetry", df, typed, outcomes, kept, pk_by_label,
                                 [*MEASURES, "pieces_produced"], ctx)
    ctx.missing.append(registry)
    _finalize("telemetry", df, canon, pk_by_label, bad, ctx)

    out = typed.loc[kept, ["machine_code", "observed_at", *MEASURES, "pieces_produced"]].copy()
    out.insert(0, "telemetry_id", [pk_by_label[lab] for lab in kept])
    return out.reset_index(drop=True)


# ============================================================================== orchestration de la transformation
def transform(bronze: dict[str, pd.DataFrame], rules: Rules | None = None, salt: str | None = None) -> SilverFrames:
    """Bronze (texte) -> Silver (typé, 3FN, tracé). Aucune écriture en base."""
    rules = rules or load_rules()
    salt = salt or os.environ.get("SILVER_PSEUDONYM_SALT")
    if not salt:
        raise BuildError("SILVER_PSEUDONYM_SALT absent : nécessaire pour pseudonymiser les opérateurs (voir .env.example).")
    ctx = _Ctx(rules=rules, log=RunLog(rules), salt=salt)

    machine = _transform_machine(bronze["machine"], ctx)
    machine_codes = set(machine["machine_code"])
    incident, operator, comment = _transform_incident(bronze["releves_incidents"], machine_codes, ctx)
    maintenance = _transform_maintenance(bronze["maintenance"], machine_codes, incident, ctx)
    telemetry = _transform_telemetry(bronze["telemetry"], dict.fromkeys(machine_codes), ctx)

    _controls(machine, telemetry, ctx)
    ctx.log.add("R20-NO-IMPUTATION", rows_in=len(telemetry), rows_changed=0,
                note="0 valeur estimée écrite dans silver.telemetry ; les estimations du temps B vivent dans "
                     "silver.measurement_estimate (étape silver.impute)")

    reference = {
        "ref_shift": pd.DataFrame({"shift_code": list(rules.shift_hours)}),
        "ref_shift_hour": pd.DataFrame(
            sorted((h, s) for h, s in rules.hour_to_shift().items()), columns=["hour_of_day", "shift_code"]
        ),
        "ref_maintenance_type": pd.DataFrame(
            list(rules.maintenance_types.items()), columns=["maintenance_type", "action_type"]
        ),
    }
    dedup = pd.concat(ctx.dedup, ignore_index=True) if ctx.dedup else pd.DataFrame()
    if len(dedup):
        dedup["retained_source_record_index"] = dedup["retained_source_record_index"].astype("Int64")
    missing = pd.concat(ctx.missing, ignore_index=True)
    quarantine = pd.concat(ctx.quarantine, ignore_index=True) if ctx.quarantine else pd.DataFrame(
        columns=["entity_table", "batch_id", "source_record_index", "row_checksum", "reason", "detail", "source_values"]
    )
    return SilverFrames(
        reference=reference,
        entities={"machine": machine, "operator": operator, "telemetry": telemetry, "incident": incident,
                  "incident_comment": comment, "maintenance": maintenance},
        sources=ctx.sources,
        dedup_log=dedup,
        missing=missing,
        quarantine=quarantine,
        transformation_log=pd.DataFrame(ctx.log.entries),
        value_override=pd.concat(ctx.overrides, ignore_index=True) if ctx.overrides else pd.DataFrame(
            columns=["rule_id", "rule_version", "entity_table", "entity_pk", "column_name", "source_value",
                     "silver_value", "batch_id", "source_record_index", "justification"]
        ),
        bronze_rows=ctx.bronze_rows,
        policies=dict(rules.policies),
    )


def _controls(machine: pd.DataFrame, telemetry: pd.DataFrame, ctx: _Ctx) -> None:
    """Contrôles de plausibilité : signalent, ne modifient JAMAIS une valeur."""
    cap = dict(zip(machine["machine_code"], machine["max_hourly_capacity_pieces"]))
    pieces = telemetry["pieces_produced"]
    limit = telemetry["machine_code"].map(cap)
    over = int(((pieces.notna()) & (limit.notna()) & (pieces.astype(float) > limit.astype(float))).sum())
    ctx.log.add("R21-CHECK-CAPACITY", silver_table="telemetry", column="pieces_produced > max_hourly_capacity_pieces",
                rows_in=len(telemetry), rows_flagged=over,
                note=f"{over} relevés dépassent la capacité horaire du référentiel : indication constructeur non respectée sur site (Q4), information seulement")
    for col in MEASURES:
        values = telemetry[col].dropna()
        if values.empty:
            continue
        lo, hi = values.min(), values.max()
        counts = values.value_counts()
        plateau = {v: int(counts[v]) for v in (lo, hi) if counts[v] > 1}
        ctx.log.add("R22-CHECK-CLIPPING", silver_table="telemetry", column=col, rows_in=len(values),
                    rows_flagged=sum(plateau.values()),
                    note=f"extrêmes {lo} et {hi} ; valeurs répétées aux extrêmes : "
                         f"{ {str(k): v for k, v in plateau.items()} } (bornes capteur potentiellement fausses, Q5 : jamais utilisées pour rejeter)")


# ============================================================================== chargement
def _records(df: pd.DataFrame) -> list[dict]:
    return df.astype(object).where(df.notna(), None).to_dict("records")


def _insert(conn, table, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    records = _records(df)
    for start in range(0, len(records), LOAD_CHUNK):
        conn.execute(table.__table__.insert(), records[start:start + LOAD_CHUNK])
    return len(records)


def load(
    engine: Engine,
    frames: SilverFrames,
    batch_ids: list[uuid.UUID],
    *,
    replace: bool = False,
    publication_status: str | None = None,
    rules: Rules | None = None,
) -> uuid.UUID:
    """Écrit le Silver en UNE transaction (tout ou rien). Le Bronze n'est jamais modifié.

    `publication_status` : par défaut déduit des règles (PUBLIE si aucune validation métier n'est attendue).
    """
    rules = rules or load_rules()
    publication_status = publication_status or rules.publication_status()
    run_id = uuid.uuid4()
    started = datetime.now(timezone.utc)
    batches = check_batches(engine, batch_ids, allow_partial=bool(rules.policies.get("allow_partial_batches")))
    try:
        with engine.begin() as conn:
            existing = conn.execute(text("SELECT count(*) FROM silver.machine")).scalar_one()
            if existing and not replace:
                raise BuildError("le Silver contient déjà des données : relancer avec replace=True (--replace).")
            conn.execute(text("UPDATE silver.run SET status='SUPERSEDED' WHERE status IN ('SUCCEEDED','BUILDING')"))
            conn.execute(text("TRUNCATE " + ", ".join(f"silver.{t}" for t in M.REBUILT_TABLES) + " RESTART IDENTITY CASCADE"))
            conn.execute(M.Run.__table__.insert(), [{
                "silver_run_id": run_id, "started_at": started, "status": "BUILDING",
                "publication_status": publication_status, "rules_version": rules.version,
                "code_version": code_version(), "policies": json.dumps(frames.policies),
            }])
            conn.execute(M.RunBatch.__table__.insert(), [
                {"silver_run_id": run_id, "batch_id": r.batch_id, "bronze_status": r.status} for r in batches.itertuples()
            ])
            for name, df in frames.reference.items():
                _insert(conn, getattr(M, "".join(p.title() for p in name.split("_"))), df)
            _insert(conn, M.Machine, frames.entities["machine"])
            _insert(conn, M.Operator, frames.entities["operator"])
            _insert(conn, M.Telemetry, frames.entities["telemetry"])
            _insert(conn, M.Incident, frames.entities["incident"])
            _insert(conn, M.IncidentComment, frames.entities["incident_comment"])
            _insert(conn, M.Maintenance, frames.entities["maintenance"])
            for entity, table in M.SOURCE_TABLES.items():
                _insert(conn, table, frames.sources[entity].assign(silver_run_id=run_id))
            _insert(conn, M.DedupLog, frames.dedup_log.assign(silver_run_id=run_id))
            _insert(conn, M.MissingValue, frames.missing.assign(silver_run_id=run_id))
            _insert(conn, M.Quarantine, frames.quarantine.assign(silver_run_id=run_id))
            _insert(conn, M.TransformationLog, frames.transformation_log.assign(silver_run_id=run_id))
            _insert(conn, M.ValueOverride, frames.value_override.assign(silver_run_id=run_id))
            # Séquences d'identité recalées d'après les données chargées (on ne relit pas operator : lecture interdite, Q14).
            for table, column, frame in (("operator", "operator_id", frames.entities["operator"]),
                                         ("telemetry", "telemetry_id", frames.entities["telemetry"])):
                if len(frame):
                    conn.execute(text(f"SELECT setval(pg_get_serial_sequence('silver.{table}', '{column}'), :last, true)"),
                                 {"last": int(frame[column].max())})
            summary = {
                "silver_rows": {k: len(v) for k, v in frames.entities.items()},
                "source_links": {k: len(v) for k, v in frames.sources.items()},
                "dedup_log": frames.dedup_log["decision"].value_counts().to_dict() if len(frames.dedup_log) else {},
                "value_overrides": len(frames.value_override),
                "missing_values": len(frames.missing),
                "quarantine": len(frames.quarantine),
            }
            conn.execute(
                text("UPDATE silver.run SET status='SUCCEEDED', ended_at=:ended, summary=:summary WHERE silver_run_id=:rid"),
                {"ended": datetime.now(timezone.utc), "summary": json.dumps(summary), "rid": run_id},
            )
    except Exception as exc:
        # La transaction est annulée (état précédent intact) ; on garde seulement une trace de l'échec.
        with engine.begin() as conn:
            conn.execute(M.Run.__table__.insert(), [{
                "silver_run_id": run_id, "started_at": started, "ended_at": datetime.now(timezone.utc), "status": "FAILED",
                "publication_status": "EN_REVUE", "rules_version": rules.version, "code_version": code_version(),
                "policies": json.dumps(frames.policies), "summary": json.dumps({"error": f"{type(exc).__name__}: {exc}"[:500]}),
            }])
        raise
    return run_id


# ============================================================================== bilan de rapprochement
def reconcile(engine: Engine, run_id: uuid.UUID) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Par entité et par lot : lignes Bronze lues = liées au Silver + en quarantaine. Explique chaque écart."""
    per_batch, per_entity = [], []
    with engine.connect() as conn:
        batches = pd.read_sql(text("SELECT batch_id FROM silver.run_batch WHERE silver_run_id = :r"), conn, params={"r": run_id})["batch_id"].tolist()
        for entity, table in M.SOURCE_TABLES.items():
            bronze_t = M.BRONZE_TABLE[entity]
            def q(sql: str) -> pd.DataFrame:
                params = {k: v for k, v in {"ids": batches, "e": entity}.items() if f":{k}" in sql}
                return pd.read_sql(text(sql).bindparams(bindparam("ids", expanding=True)), conn, params=params)

            bronze = q(f"SELECT batch_id, count(*) AS bronze_rows FROM bronze.{bronze_t} WHERE batch_id IN :ids GROUP BY 1")
            linked = q(f"SELECT batch_id, count(*) AS linked_to_silver FROM silver.{entity}_source WHERE batch_id IN :ids GROUP BY 1")
            quarantined = q("SELECT batch_id, count(*) AS quarantined FROM silver.quarantine WHERE entity_table = :e AND batch_id IN :ids GROUP BY 1")
            decisions = q("SELECT batch_id, decision, count(*) AS n FROM silver.dedup_log WHERE entity_table = :e AND batch_id IN :ids GROUP BY 1, 2")
            frame = bronze.merge(linked, on="batch_id", how="left").merge(quarantined, on="batch_id", how="left").fillna(0)
            for decision, col in ((DECISION_COPY, "copies_absorbed"), (DECISION_SUPERSEDED, "superseded"),
                                  (DECISION_PENDING, "pending"), (DECISION_CONSOLIDATED, "consolidated")):
                d = decisions[decisions["decision"] == decision][["batch_id", "n"]].rename(columns={"n": col})
                frame = frame.merge(d, on="batch_id", how="left")
            frame = frame.fillna(0)
            for col in frame.columns.drop("batch_id"):
                frame[col] = frame[col].astype(int)
            frame.insert(0, "entity", entity)
            frame["gap"] = frame["bronze_rows"] - frame["linked_to_silver"] - frame["quarantined"]
            per_batch.append(frame)
            silver_rows = conn.execute(text(f"SELECT count(*) FROM silver.{entity}")).scalar_one()
            n_bronze, n_linked, n_quar = frame["bronze_rows"].sum(), frame["linked_to_silver"].sum(), frame["quarantined"].sum()
            copies = int(frame["copies_absorbed"].sum())
            # Lignes Bronze qui ne forment pas une ligne Silver propre : remplacées (keep_last) ou fusionnées (moyenne).
            merged = int(frame["superseded"].sum() + frame["consolidated"].sum() - conn.execute(text(
                "SELECT count(DISTINCT entity_pk) FROM silver.dedup_log WHERE entity_table = :e AND decision = 'CONSOLIDE'"), {"e": entity}).scalar_one())
            per_entity.append({
                "entity": entity, "bronze_rows": int(n_bronze), "copies_absorbed": copies, "replaced_or_merged": merged,
                "quarantined": int(n_quar), "silver_rows": silver_rows,
                "expected_silver_rows": int(n_bronze - n_quar - copies - merged),
                "pending_rows": int(frame["pending"].sum()),
                "ok": bool(frame["gap"].eq(0).all() and silver_rows == n_bronze - n_quar - copies - merged),
            })
    return pd.concat(per_batch, ignore_index=True), pd.DataFrame(per_entity)


# ============================================================================== artefacts
def write_artifacts(engine: Engine, run_id: uuid.UUID, frames: SilverFrames, batches: pd.DataFrame, folder: Path | None = None) -> Path:
    """Manifeste + journaux dans artifacts/silver/<silver_run_id>/ (dossier non versionné)."""
    folder = folder or ARTIFACTS_DIR / str(run_id)
    folder.mkdir(parents=True, exist_ok=True)
    with engine.connect() as conn:
        run = pd.read_sql(text("SELECT * FROM silver.run WHERE silver_run_id = :r"), conn, params={"r": run_id}).iloc[0]
    manifest = {
        "silver_run_id": str(run_id),
        "status": run["status"],
        "publication_status": run["publication_status"],
        "rules_version": run["rules_version"],
        "code_version": run["code_version"],
        "started_at": run["started_at"].isoformat(),
        "ended_at": run["ended_at"].isoformat() if pd.notna(run["ended_at"]) else None,
        "policies": json.loads(run["policies"]),
        "bronze_batches": [{"batch_id": str(r.batch_id), "status": r.status, "started_at": r.started_at.isoformat()} for r in batches.itertuples()],
        "summary": json.loads(run["summary"]),
    }
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    frames.transformation_log.to_csv(folder / "transformation_log.csv", index=False, encoding="utf-8")
    if len(frames.dedup_log):
        frames.dedup_log[frames.dedup_log["decision"] != DECISION_COPY].to_csv(folder / "dedup_conflits.csv", index=False)
        frames.dedup_log[frames.dedup_log["decision"] == DECISION_COPY].groupby(["entity_table", "rule_id"]).size().rename("lignes_absorbees").reset_index().to_csv(folder / "dedup_copies_resume.csv", index=False)
    frames.missing.to_csv(folder / "registre_manquants.csv", index=False, encoding="utf-8")
    frames.value_override.to_csv(folder / "valeurs_modifiees.csv", index=False, encoding="utf-8")
    return folder


# ============================================================================== CLI
def _parse_batches(engine: Engine, values: list[str]) -> list[uuid.UUID]:
    if not values or values == ["all"]:
        listed = list_batches(engine)
        return listed.loc[listed["status"] == ADMISSIBLE_STATUS, "batch_id"].tolist()
    return [uuid.UUID(v) for raw in values for v in raw.split(",") if v.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Construit le Silver depuis les lots Bronze choisis.")
    parser.add_argument("--bronze-batch", action="append", default=[], help="batch_id (répétable, ou 'all' = lots SUCCEEDED)")
    parser.add_argument("--check", action="store_true", help="lit, vérifie et transforme en mémoire, sans rien écrire")
    parser.add_argument("--replace", action="store_true", help="remplace le contenu Silver existant")
    parser.add_argument("--allow-partial", action="store_true", help="admet un lot PARTIAL")
    parser.add_argument("--no-impute", action="store_true", help="ne lance pas le temps B (estimations) après le chargement")
    args = parser.parse_args(argv)

    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    rules = load_rules()
    try:
        batch_ids = _parse_batches(engine, args.bronze_batch)
        if not batch_ids:
            raise BuildError("aucun lot Bronze admissible : indiquer --bronze-batch <UUID>.")
        batches = check_batches(engine, batch_ids, args.allow_partial or bool(rules.policies.get("allow_partial_batches")))
        bronze = read_bronze(engine, batches["batch_id"].tolist(), args.allow_partial or bool(rules.policies.get("allow_partial_batches")))
        checks = verify_checksums(bronze)
        print(batches.to_string(index=False)); print(checks.to_string(index=False))
        if checks["checksum_mismatch"].sum():
            raise BuildError("checksum Bronze incohérent : lecture refusée.")
        frames = transform(bronze, rules)
        print({k: len(v) for k, v in frames.entities.items()}, "| dedup_log:", len(frames.dedup_log),
              "| manquants:", len(frames.missing), "| quarantaine:", len(frames.quarantine))
        if args.check:
            print("--check : rien n'a été écrit.")
            return 0
        run_id = load(engine, frames, batches["batch_id"].tolist(), replace=args.replace, rules=rules)
        if not args.no_impute:
            from silver import impute  # import tardif : impute dépend de build.BuildError

            report = impute.apply(engine, run_id, rules)
            print("imputation :", report)
        by_batch, by_entity = reconcile(engine, run_id)
        folder = write_artifacts(engine, run_id, frames, batches)
        print(by_entity.to_string(index=False)); print(f"silver_run_id={run_id}\nartefacts : {folder}")
        return 0 if by_entity["ok"].all() else 2
    except BuildError as exc:
        print(f"ARRET : {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
