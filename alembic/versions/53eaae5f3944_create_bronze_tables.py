"""create bronze tables

Revision ID: 53eaae5f3944
Revises: 
Create Date: 2026-12-10 13:46:56.313234

Migration manuelle : le schéma `bronze` n'existe pas encore, l'autogénération ne peut donc pas
le créer. Les champs source sont figés ici (copie volontaire du contrat à cette date).
Le DDL de machine.sql n'est PAS repris : seules comptent les colonnes lues dans les INSERT.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "53eaae5f3944"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "bronze"

SOURCE_FIELDS: dict[str, tuple[str, ...]] = {
    "telemetry": (
        "machine_id", "timestamp", "temperature_c", "pressure_bar",
        "voltage_mean_v", "rotation_mean_rpm", "pieces_produced",
    ),
    "releves_incidents": (
        "incident_id", "date", "time", "operator_name", "machine_id", "severity",
        "operator_badge", "comment", "shift", "type_surchauffe", "type_baisse_pression",
        "type_vibration", "type_bruit_mecanique", "type_surconsommation",
        "type_blocage_mecanique", "type_alarme_capteur", "type_arret_urgence",
        "type_defaut_qualite",
    ),
    "machine": (
        "machine_code", "commissioning_date", "max_daily_capacity",
        "max_hourly_capacity_pieces", "model", "production_line", "location", "criticality",
    ),
    "maintenance": (
        "maintenance_id", "machine_code", "maintenance_at", "maintenance_type",
        "action_type", "component", "description", "related_incident_id", "duration_hours",
    ),
}


def _create_source_table(table: str, fields: tuple[str, ...]) -> None:
    columns: list[sa.Column] = [
        sa.Column(
            "batch_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey(f"{SCHEMA}.ingestion_batch.batch_id"),
            primary_key=True,
        ),
        sa.Column("source_record_index", sa.Integer(), primary_key=True),
        sa.Column("row_checksum", sa.CHAR(64), nullable=False),
        sa.Column("completeness_ratio", sa.Numeric(6, 5), nullable=False),
    ]
    for name in fields:
        columns += [
            sa.Column(name, sa.Text(), nullable=True),
            sa.Column(f"{name}__orthogonal", sa.Text(), nullable=False),
            sa.Column(f"{name}__semantic", sa.Text(), nullable=False),
        ]
    op.create_table(
        table,
        *columns,
        sa.CheckConstraint("completeness_ratio BETWEEN 0 AND 1", name=f"ck_{table}_completeness"),
        schema=SCHEMA,
    )


def upgrade() -> None:
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    op.create_table(
        "ingestion_batch",
        sa.Column("batch_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("datetime", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("total_duration", sa.Numeric(12, 3), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("sources_summary", sa.Text(), nullable=True),
        schema=SCHEMA,
    )
    for table, fields in SOURCE_FIELDS.items():
        _create_source_table(table, fields)


def downgrade() -> None:
    for table in reversed(list(SOURCE_FIELDS)):
        op.drop_table(table, schema=SCHEMA)
    op.drop_table("ingestion_batch", schema=SCHEMA)
    op.execute(f"DROP SCHEMA IF EXISTS {SCHEMA}")
