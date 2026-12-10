"""Modèles SQLAlchemy 2.x du schéma `bronze` : un modèle par source + le registre des lots.

Pour chaque champ source `x` : `x` TEXT (valeur d'origine, nullable), `x__orthogonal` TEXT NOT NULL
et `x__semantic` TEXT NOT NULL (types inférés, hypothèses documentées). Aucune conversion métier.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from uuid import UUID

from sqlalchemy import CHAR, CheckConstraint, DateTime, ForeignKey, Integer, Numeric, Text, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from bronze.contract import (
    MACHINE,
    MAINTENANCE,
    ORTHOGONAL_SUFFIX,
    RELEVES_INCIDENTS,
    SCHEMA,
    SEMANTIC_SUFFIX,
    TECHNICAL_COLUMNS,
    TELEMETRY,
    SourceSpec,
)


class Base(DeclarativeBase):
    pass


class IngestionBatch(Base):
    """Une ligne par exécution de l'ingestion."""

    __tablename__ = "ingestion_batch"
    __table_args__ = {"schema": SCHEMA}

    batch_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    # `datetime` = instant de début (UTC) ; on importe le module sous `dt` pour ne pas masquer le type.
    datetime: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    total_duration: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))  # secondes
    status: Mapped[str] = mapped_column(Text, nullable=False)
    sources_summary: Mapped[str | None] = mapped_column(Text)  # JSON sérialisé


def _check_fields(table: str, fields: tuple[str, ...]) -> None:
    for name in fields:
        if name in TECHNICAL_COLUMNS or name.endswith((ORTHOGONAL_SUFFIX, SEMANTIC_SUFFIX)):
            raise ValueError(f"{table}.{name} entre en collision avec une colonne technique")


def make_source_model(class_name: str, spec: SourceSpec) -> type[Base]:
    """Construit le modèle d'une source : colonnes techniques + 3 colonnes par champ source."""
    _check_fields(spec.table, spec.fields)
    attributes: dict[str, object] = {
        "__tablename__": spec.table,
        "__table_args__": (
            CheckConstraint("completeness_ratio BETWEEN 0 AND 1", name=f"ck_{spec.table}_completeness"),
            {"schema": SCHEMA},
        ),
        "batch_id": mapped_column(
            Uuid(as_uuid=True), ForeignKey(f"{SCHEMA}.ingestion_batch.batch_id"), primary_key=True
        ),
        "source_record_index": mapped_column(Integer, primary_key=True),
        "row_checksum": mapped_column(CHAR(64), nullable=False),
        "completeness_ratio": mapped_column(Numeric(6, 5), nullable=False),
    }
    for name in spec.fields:
        attributes[name] = mapped_column(Text)
        attributes[f"{name}{ORTHOGONAL_SUFFIX}"] = mapped_column(Text, nullable=False)
        attributes[f"{name}{SEMANTIC_SUFFIX}"] = mapped_column(Text, nullable=False)
    return type(class_name, (Base,), attributes)


Telemetry = make_source_model("Telemetry", TELEMETRY)
ReleveIncident = make_source_model("ReleveIncident", RELEVES_INCIDENTS)
Machine = make_source_model("Machine", MACHINE)
Maintenance = make_source_model("Maintenance", MAINTENANCE)

SOURCE_MODELS: dict[str, type[Base]] = {
    "telemetry": Telemetry,
    "releves_incidents": ReleveIncident,
    "machine": Machine,
    "maintenance": Maintenance,
}


def expected_columns() -> dict[str, int]:
    """Nombre de colonnes prévu par table : 4 techniques + 3 par champ source."""
    return {
        "ingestion_batch": len(IngestionBatch.__table__.columns),
        **{name: len(model.__table__.columns) for name, model in SOURCE_MODELS.items()},
    }
