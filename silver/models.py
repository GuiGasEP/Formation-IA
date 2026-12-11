"""Modèles SQLAlchemy 2.x du schéma `silver` (3FN) : entités, références, traçabilité, journaux.

Principes :
- une table = un objet métier (machine, observation, incident, intervention, opérateur) ;
- une valeur n'est stockée qu'une fois (équipe, type d'action, libellé : dérivés, non recopiés) ;
- chaque ligne Silver renvoie à ses lignes Bronze `(batch_id, source_record_index, row_checksum)`
  par les tables `*_source` (clé étrangère réelle vers la clé primaire du Bronze) ;
- aucune contrainte d'unicité sur (machine, heure) : la décision de déduplication est métier.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from bronze.models import Base
from silver.contract import SCHEMA

S = {"schema": SCHEMA}


# ----------------------------------------------------------------------------- registre des constructions
class Run(Base):
    """Une construction du Silver : manifeste (lots lus, version des règles et du code, état de publication)."""

    __tablename__ = "run"
    __table_args__ = S

    silver_run_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False)  # BUILDING | SUCCEEDED | FAILED | SUPERSEDED
    publication_status: Mapped[str] = mapped_column(Text, nullable=False)  # EN_REVUE | PUBLIE
    rules_version: Mapped[str] = mapped_column(Text, nullable=False)
    code_version: Mapped[str] = mapped_column(Text, nullable=False)
    policies: Mapped[str | None] = mapped_column(Text)  # JSON sérialisé
    summary: Mapped[str | None] = mapped_column(Text)  # JSON sérialisé (volumes, erreur éventuelle)


class RunBatch(Base):
    """Lots Bronze lus par une construction, avec leur statut au moment de la lecture."""

    __tablename__ = "run_batch"
    __table_args__ = S

    silver_run_id: Mapped[UUID] = mapped_column(ForeignKey(f"{SCHEMA}.run.silver_run_id"), primary_key=True)
    batch_id: Mapped[UUID] = mapped_column(ForeignKey("bronze.ingestion_batch.batch_id"), primary_key=True)
    bronze_status: Mapped[str] = mapped_column(Text, nullable=False)


# ----------------------------------------------------------------------------- références (valeurs dérivées)
class RefShift(Base):
    __tablename__ = "ref_shift"
    __table_args__ = S

    shift_code: Mapped[str] = mapped_column(String(16), primary_key=True)


class RefShiftHour(Base):
    """Heure du jour -> équipe (3x8) : remplace la colonne `shift` recopiée sur chaque incident."""

    __tablename__ = "ref_shift_hour"
    __table_args__ = (CheckConstraint("hour_of_day BETWEEN 0 AND 23", name="ck_ref_shift_hour"), S)

    hour_of_day: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    shift_code: Mapped[str] = mapped_column(ForeignKey(f"{SCHEMA}.ref_shift.shift_code"), nullable=False)


class RefMaintenanceType(Base):
    """Type d'intervention -> type d'action : remplace `action_type` recopié sur chaque intervention."""

    __tablename__ = "ref_maintenance_type"
    __table_args__ = S

    maintenance_type: Mapped[str] = mapped_column(String(16), primary_key=True)
    action_type: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)


# ----------------------------------------------------------------------------- entités
class Machine(Base):
    """Une machine du référentiel. Granularité : 1 ligne = 1 `machine_code`."""

    __tablename__ = "machine"
    __table_args__ = (
        CheckConstraint("criticality IN ('LOW','MEDIUM','HIGH')", name="ck_machine_criticality"),
        S,
    )

    machine_code: Mapped[str] = mapped_column(String(16), primary_key=True)
    commissioning_date: Mapped[dt.date | None] = mapped_column(Date)
    max_daily_capacity: Mapped[int | None] = mapped_column(Integer)
    max_hourly_capacity_pieces: Mapped[int | None] = mapped_column(Integer)
    model: Mapped[str | None] = mapped_column(String(32))
    production_line: Mapped[str | None] = mapped_column(String(16))
    location: Mapped[str | None] = mapped_column(String(16))
    criticality: Mapped[str | None] = mapped_column(String(8))


class Operator(Base):
    """Un opérateur, sous pseudonyme. Dépendance observée : nom -> badge (l'inverse est fausse)."""

    __tablename__ = "operator"
    __table_args__ = S

    operator_id: Mapped[int] = mapped_column(Integer, Identity(always=False), primary_key=True)
    name_pseudo: Mapped[str] = mapped_column(CHAR(16), nullable=False, unique=True)
    badge_pseudo: Mapped[str] = mapped_column(CHAR(16), nullable=False)


class Telemetry(Base):
    """Une observation de capteurs. Granularité : 1 ligne = 1 relevé horaire d'une machine.

    Heure en UTC (règle métier Q2). Pas d'unicité (machine, heure) imposée par la base : la règle « dernière
    reçue » (Q1) est appliquée par le build et journalisée, les lignes remplacées restent liées dans
    `telemetry_source`.
    """

    __tablename__ = "telemetry"
    __table_args__ = (Index("ix_silver_telemetry_machine_time", "machine_code", "observed_at"), S)

    telemetry_id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    machine_code: Mapped[str] = mapped_column(ForeignKey(f"{SCHEMA}.machine.machine_code"), nullable=False)
    observed_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    temperature_c: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    pressure_bar: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    voltage_mean_v: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    rotation_mean_rpm: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    pieces_produced: Mapped[int | None] = mapped_column(Integer)


class Incident(Base):
    """Un incident signalé par un opérateur. L'équipe est dérivée de l'heure UTC (vue `v_incident`).

    Source de vérité de la machine pour les interventions liées (Q3) : `(incident_id, machine_code)` est unique
    pour qu'une intervention puisse s'y référer par clé étrangère composite.
    """

    __tablename__ = "incident"
    __table_args__ = (
        CheckConstraint("severity BETWEEN 1 AND 5", name="ck_incident_severity"),
        UniqueConstraint("incident_id", "machine_code", name="uq_incident_id_machine"),
        S,
    )

    incident_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    machine_code: Mapped[str] = mapped_column(ForeignKey(f"{SCHEMA}.machine.machine_code"), nullable=False)
    occurred_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    severity: Mapped[int | None] = mapped_column(SmallInteger)
    operator_id: Mapped[int | None] = mapped_column(ForeignKey(f"{SCHEMA}.operator.operator_id"))
    type_surchauffe: Mapped[bool | None] = mapped_column(Boolean)
    type_baisse_pression: Mapped[bool | None] = mapped_column(Boolean)
    type_vibration: Mapped[bool | None] = mapped_column(Boolean)
    type_bruit_mecanique: Mapped[bool | None] = mapped_column(Boolean)
    type_surconsommation: Mapped[bool | None] = mapped_column(Boolean)
    type_blocage_mecanique: Mapped[bool | None] = mapped_column(Boolean)
    type_alarme_capteur: Mapped[bool | None] = mapped_column(Boolean)
    type_arret_urgence: Mapped[bool | None] = mapped_column(Boolean)
    type_defaut_qualite: Mapped[bool | None] = mapped_column(Boolean)


class IncidentComment(Base):
    """Commentaire libre isolé (relation 1:1) pour restreindre son accès. Jamais affiché dans les rapports."""

    __tablename__ = "incident_comment"
    __table_args__ = S

    incident_id: Mapped[str] = mapped_column(ForeignKey(f"{SCHEMA}.incident.incident_id"), primary_key=True)
    comment: Mapped[str] = mapped_column(Text, nullable=False)


class Maintenance(Base):
    """Une intervention. `action_type` est dérivé (vue `v_maintenance`) ; `description` est saisie à la main (Q8).

    Pour une intervention liée à un incident, la machine est celle de l'incident (Q3) : la clé étrangère
    composite `(related_incident_id, machine_code)` l'impose (inactive quand `related_incident_id` est NULL).
    """

    __tablename__ = "maintenance"
    __table_args__ = (
        ForeignKeyConstraint(
            ["related_incident_id", "machine_code"],
            [f"{SCHEMA}.incident.incident_id", f"{SCHEMA}.incident.machine_code"],
            name="fk_maintenance_incident_machine",
        ),
        S,
    )

    maintenance_id: Mapped[int] = mapped_column(Integer, autoincrement=False, primary_key=True)
    machine_code: Mapped[str] = mapped_column(ForeignKey(f"{SCHEMA}.machine.machine_code"), nullable=False)
    maintenance_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    maintenance_type: Mapped[str] = mapped_column(
        ForeignKey(f"{SCHEMA}.ref_maintenance_type.maintenance_type"), nullable=False
    )
    component: Mapped[str | None] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(Text)
    related_incident_id: Mapped[str | None] = mapped_column(String(16))
    duration_hours: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))


# ----------------------------------------------------------------------------- traçabilité vers le Bronze
def _source_table(name: str, bronze_table: str, entity_fk: str, *, entity_col: str):
    """Fabrique une table de provenance : (batch_id, source_record_index) -> ligne Silver."""
    attributes = {
        "__tablename__": f"{name}_source",
        "__table_args__": (
            ForeignKeyConstraint(
                ["batch_id", "source_record_index"],
                [f"bronze.{bronze_table}.batch_id", f"bronze.{bronze_table}.source_record_index"],
            ),
            Index(f"ix_silver_{name}_source_entity", entity_col),
            S,
        ),
        "batch_id": mapped_column(Uuid(as_uuid=True), primary_key=True),
        "source_record_index": mapped_column(Integer, primary_key=True),
        "row_checksum": mapped_column(CHAR(64), nullable=False),
        entity_col: mapped_column(ForeignKey(entity_fk), nullable=False),
        "silver_run_id": mapped_column(ForeignKey(f"{SCHEMA}.run.silver_run_id"), nullable=False),
    }
    return type(f"{name.title()}Source", (Base,), attributes)


MachineSource = _source_table("machine", "machine", f"{SCHEMA}.machine.machine_code", entity_col="machine_code")
TelemetrySource = _source_table("telemetry", "telemetry", f"{SCHEMA}.telemetry.telemetry_id", entity_col="telemetry_id")
IncidentSource = _source_table(
    "incident", "releves_incidents", f"{SCHEMA}.incident.incident_id", entity_col="incident_id"
)
MaintenanceSource = _source_table(
    "maintenance", "maintenance", f"{SCHEMA}.maintenance.maintenance_id", entity_col="maintenance_id"
)

SOURCE_TABLES = {
    "machine": MachineSource,
    "telemetry": TelemetrySource,
    "incident": IncidentSource,
    "maintenance": MaintenanceSource,
}
# Table Bronze alimentant chaque entité Silver.
BRONZE_TABLE = {
    "machine": "machine",
    "telemetry": "telemetry",
    "incident": "releves_incidents",
    "maintenance": "maintenance",
}


# ----------------------------------------------------------------------------- journaux
class TransformationLog(Base):
    """Une ligne par règle appliquée (ou contrôlée) : avant/après, volumes, justification, validation."""

    __tablename__ = "transformation_log"
    __table_args__ = S

    log_id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    silver_run_id: Mapped[UUID] = mapped_column(ForeignKey(f"{SCHEMA}.run.silver_run_id"), nullable=False)
    rule_id: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    bronze_table: Mapped[str | None] = mapped_column(Text)
    silver_table: Mapped[str | None] = mapped_column(Text)
    column_name: Mapped[str | None] = mapped_column(Text)
    rows_in: Mapped[int] = mapped_column(Integer, nullable=False)
    rows_changed: Mapped[int] = mapped_column(Integer, nullable=False)
    rows_failed: Mapped[int] = mapped_column(Integer, nullable=False)
    rows_flagged: Mapped[int] = mapped_column(Integer, nullable=False)
    example_before: Mapped[str | None] = mapped_column(Text)
    example_after: Mapped[str | None] = mapped_column(Text)
    justification: Mapped[str] = mapped_column(Text, nullable=False)
    business_validation: Mapped[str] = mapped_column(Text, nullable=False)


class DedupLog(Base):
    """Une ligne par ligne Bronze dédupliquée, en attente ou consolidée, avec la règle et le motif."""

    __tablename__ = "dedup_log"
    __table_args__ = (
        Index("ix_silver_dedup_entity", "entity_table", "decision", "entity_pk"),
        Index("ix_silver_dedup_source", "batch_id", "source_record_index"),
        S,
    )

    dedup_id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    silver_run_id: Mapped[UUID] = mapped_column(ForeignKey(f"{SCHEMA}.run.silver_run_id"), nullable=False)
    rule_id: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    entity_table: Mapped[str] = mapped_column(Text, nullable=False)
    decision: Mapped[str] = mapped_column(Text, nullable=False)  # ABSORBE_COPIE | ABSORBE_REMPLACE | EN_ATTENTE | CONSOLIDE
    group_key: Mapped[str] = mapped_column(Text, nullable=False)
    batch_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_record_index: Mapped[int] = mapped_column(Integer, nullable=False)
    row_checksum: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    entity_pk: Mapped[str] = mapped_column(Text, nullable=False)  # clé de la ligne Silver concernée
    retained_batch_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    retained_source_record_index: Mapped[int | None] = mapped_column(Integer)
    justification: Mapped[str] = mapped_column(Text, nullable=False)


class MissingValue(Base):
    """Registre des NULL Silver : colonne, valeur source, cause, lien Bronze, statut de la décision."""

    __tablename__ = "missing_value"
    __table_args__ = (Index("ix_silver_missing_entity", "entity_table", "entity_pk"), S)

    missing_id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    silver_run_id: Mapped[UUID] = mapped_column(ForeignKey(f"{SCHEMA}.run.silver_run_id"), nullable=False)
    entity_table: Mapped[str] = mapped_column(Text, nullable=False)
    entity_pk: Mapped[str] = mapped_column(Text, nullable=False)
    column_name: Mapped[str] = mapped_column(Text, nullable=False)
    batch_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_record_index: Mapped[int] = mapped_column(Integer, nullable=False)
    source_value: Mapped[str | None] = mapped_column(Text)  # '' (CSV vide) distinct de NULL (SQL)
    cause: Mapped[str] = mapped_column(Text, nullable=False)
    cause_detail: Mapped[str | None] = mapped_column(Text)
    decision_status: Mapped[str] = mapped_column(Text, nullable=False)  # A_CONFIRMER | EXPLIQUE_PAR_REGLE


class Quarantine(Base):
    """Lignes Bronze non publiées dans Silver (orphelin, clé illisible) : jamais perdues, jamais silencieuses."""

    __tablename__ = "quarantine"
    __table_args__ = S

    quarantine_id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    silver_run_id: Mapped[UUID] = mapped_column(ForeignKey(f"{SCHEMA}.run.silver_run_id"), nullable=False)
    entity_table: Mapped[str] = mapped_column(Text, nullable=False)
    batch_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_record_index: Mapped[int] = mapped_column(Integer, nullable=False)
    row_checksum: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[str | None] = mapped_column(Text)
    source_values: Mapped[dict | None] = mapped_column(JSONB)


class ValueOverride(Base):
    """Une valeur Silver différente de la valeur source, par décision métier (ex. machine d'une intervention, Q3)."""

    __tablename__ = "value_override"
    __table_args__ = (Index("ix_silver_override_entity", "entity_table", "entity_pk"), S)

    override_id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    silver_run_id: Mapped[UUID] = mapped_column(ForeignKey(f"{SCHEMA}.run.silver_run_id"), nullable=False)
    rule_id: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    entity_table: Mapped[str] = mapped_column(Text, nullable=False)
    entity_pk: Mapped[str] = mapped_column(Text, nullable=False)
    column_name: Mapped[str] = mapped_column(Text, nullable=False)
    source_value: Mapped[str | None] = mapped_column(Text)
    silver_value: Mapped[str | None] = mapped_column(Text)
    batch_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_record_index: Mapped[int] = mapped_column(Integer, nullable=False)
    justification: Mapped[str] = mapped_column(Text, nullable=False)


# ----------------------------------------------------------------------------- temps B : imputation
class ImputationDecision(Base):
    """Politique d'imputation validée : une ligne par variable (méthode, durée maximale, statut)."""

    __tablename__ = "imputation_decision"
    __table_args__ = S

    variable: Mapped[str] = mapped_column(Text, primary_key=True)
    usage: Mapped[str] = mapped_column(Text, nullable=False)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    max_gap_hours: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))  # NULL = aucun plafond (Q15)
    rule_id: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_question: Mapped[str] = mapped_column(Text, nullable=False)
    method_status: Mapped[str] = mapped_column(Text, nullable=False)  # VALIDE
    max_gap_status: Mapped[str] = mapped_column(Text, nullable=False)  # VALIDE (pas de plafond, Q15)
    decided_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    silver_run_id: Mapped[UUID] = mapped_column(ForeignKey(f"{SCHEMA}.run.silver_run_id"), nullable=False)


class MeasurementEstimate(Base):
    """Estimation d'une mesure ABSENTE. N'écrase jamais `telemetry` : la valeur d'origine reste NULL.

    `source_telemetry_id` est la dernière mesure réellement observée (antérieure) qui a été reportée ;
    `gap_hours` est son ancienneté. `was_missing` est toujours vrai ici : tout usage aval doit le propager.
    """

    __tablename__ = "measurement_estimate"
    __table_args__ = (Index("ix_silver_estimate_source", "source_telemetry_id"), S)

    telemetry_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.telemetry.telemetry_id"), primary_key=True)
    variable: Mapped[str] = mapped_column(Text, primary_key=True)
    estimated_value: Mapped[Decimal] = mapped_column(Numeric(10, 3), nullable=False)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    rule_id: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_telemetry_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.telemetry.telemetry_id"), nullable=False)
    gap_hours: Mapped[Decimal] = mapped_column(Numeric(8, 2), nullable=False)
    was_missing: Mapped[bool] = mapped_column(Boolean, nullable=False)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    decided_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    silver_run_id: Mapped[UUID] = mapped_column(ForeignKey(f"{SCHEMA}.run.silver_run_id"), nullable=False)


class ImputationSkip(Base):
    """Absence de mesure volontairement NON estimée, avec la raison (arrêt machine, rupture, aucun antécédent...)."""

    __tablename__ = "imputation_skip"
    __table_args__ = S

    telemetry_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.telemetry.telemetry_id"), primary_key=True)
    variable: Mapped[str] = mapped_column(Text, primary_key=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    rule_id: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    decided_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    silver_run_id: Mapped[UUID] = mapped_column(ForeignKey(f"{SCHEMA}.run.silver_run_id"), nullable=False)


# Tables vidées puis rechargées à chaque construction (ordre libre : TRUNCATE ... CASCADE).
REBUILT_TABLES = (
    "ref_shift", "ref_shift_hour", "ref_maintenance_type",
    "machine", "operator", "telemetry", "incident", "incident_comment", "maintenance",
    "machine_source", "telemetry_source", "incident_source", "maintenance_source",
    "transformation_log", "dedup_log", "missing_value", "quarantine", "value_override",
    "imputation_decision", "measurement_estimate", "imputation_skip",
)