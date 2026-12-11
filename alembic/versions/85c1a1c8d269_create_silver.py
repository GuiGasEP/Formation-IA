"""create silver

Revision ID: 85c1a1c8d269
Revises: 53eaae5f3944
Create Date: 2026-12-11 13:10:15.415697

Brouillon autogénéré puis RELU et complété à la main :
- création du schéma `silver` (l'autogénération ne sait pas le créer) ;
- vues `v_incident`, `v_maintenance`, `v_telemetry_publiee` (valeurs dérivées, publication) ;
- aucune modification des tables `bronze` : les seules références vers le Bronze sont des clés étrangères
  posées côté Silver (tables `*_source`, `run_batch`) ;
- aucune contrainte d'unicité (machine, heure) : la déduplication est une décision métier.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '85c1a1c8d269'
down_revision: Union[str, Sequence[str], None] = '53eaae5f3944'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Copie volontaire des vues à cette date (une migration ne dépend pas du code applicatif).
VIEWS = {
    "v_incident": """
        SELECT i.*, rsh.shift_code AS shift
        FROM silver.incident AS i
        JOIN silver.ref_shift_hour AS rsh ON rsh.hour_of_day = EXTRACT(HOUR FROM i.occurred_at_local)::smallint
    """,
    "v_maintenance": """
        SELECT m.*, rmt.action_type,
               CASE m.maintenance_type
                   WHEN 'proactive' THEN 'Remplacement programmé ' || m.component
                   WHEN 'reactive' THEN 'Intervention corrective après ' || m.related_incident_id
               END AS description
        FROM silver.maintenance AS m
        JOIN silver.ref_maintenance_type AS rmt USING (maintenance_type)
    """,
    "v_telemetry_publiee": """
        SELECT t.*
        FROM silver.telemetry AS t
        WHERE NOT EXISTS (
            SELECT 1 FROM silver.dedup_log AS d
            WHERE d.entity_table = 'telemetry' AND d.decision = 'EN_ATTENTE' AND d.entity_pk = t.telemetry_id::text
        )
    """,
}


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("CREATE SCHEMA IF NOT EXISTS silver")
    op.create_table('machine',
    sa.Column('machine_code', sa.String(length=16), nullable=False),
    sa.Column('commissioning_date', sa.Date(), nullable=True),
    sa.Column('max_daily_capacity', sa.Integer(), nullable=True),
    sa.Column('max_hourly_capacity_pieces', sa.Integer(), nullable=True),
    sa.Column('model', sa.String(length=32), nullable=True),
    sa.Column('production_line', sa.String(length=16), nullable=True),
    sa.Column('location', sa.String(length=16), nullable=True),
    sa.Column('criticality', sa.String(length=8), nullable=True),
    sa.CheckConstraint("criticality IN ('LOW','MEDIUM','HIGH')", name='ck_machine_criticality'),
    sa.PrimaryKeyConstraint('machine_code'),
    schema='silver'
    )
    op.create_table('operator',
    sa.Column('operator_id', sa.Integer(), sa.Identity(always=False), nullable=False),
    sa.Column('name_pseudo', sa.CHAR(length=16), nullable=False),
    sa.Column('badge_pseudo', sa.CHAR(length=16), nullable=False),
    sa.PrimaryKeyConstraint('operator_id'),
    sa.UniqueConstraint('name_pseudo'),
    schema='silver'
    )
    op.create_table('ref_maintenance_type',
    sa.Column('maintenance_type', sa.String(length=16), nullable=False),
    sa.Column('action_type', sa.String(length=32), nullable=False),
    sa.PrimaryKeyConstraint('maintenance_type'),
    sa.UniqueConstraint('action_type'),
    schema='silver'
    )
    op.create_table('ref_shift',
    sa.Column('shift_code', sa.String(length=16), nullable=False),
    sa.PrimaryKeyConstraint('shift_code'),
    schema='silver'
    )
    op.create_table('run',
    sa.Column('silver_run_id', sa.Uuid(), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('publication_status', sa.Text(), nullable=False),
    sa.Column('rules_version', sa.Text(), nullable=False),
    sa.Column('code_version', sa.Text(), nullable=False),
    sa.Column('policies', sa.Text(), nullable=True),
    sa.Column('summary', sa.Text(), nullable=True),
    sa.PrimaryKeyConstraint('silver_run_id'),
    schema='silver'
    )
    op.create_table('dedup_log',
    sa.Column('dedup_id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('silver_run_id', sa.Uuid(), nullable=False),
    sa.Column('rule_id', sa.Text(), nullable=False),
    sa.Column('rule_version', sa.Integer(), nullable=False),
    sa.Column('entity_table', sa.Text(), nullable=False),
    sa.Column('decision', sa.Text(), nullable=False),
    sa.Column('group_key', sa.Text(), nullable=False),
    sa.Column('batch_id', sa.Uuid(), nullable=False),
    sa.Column('source_record_index', sa.Integer(), nullable=False),
    sa.Column('row_checksum', sa.CHAR(length=64), nullable=False),
    sa.Column('entity_pk', sa.Text(), nullable=False),
    sa.Column('retained_batch_id', sa.Uuid(), nullable=True),
    sa.Column('retained_source_record_index', sa.Integer(), nullable=True),
    sa.Column('justification', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
    sa.PrimaryKeyConstraint('dedup_id'),
    schema='silver'
    )
    op.create_index('ix_silver_dedup_entity', 'dedup_log', ['entity_table', 'decision', 'entity_pk'], unique=False, schema='silver')
    op.create_index('ix_silver_dedup_source', 'dedup_log', ['batch_id', 'source_record_index'], unique=False, schema='silver')
    op.create_table('incident',
    sa.Column('incident_id', sa.String(length=16), nullable=False),
    sa.Column('machine_code', sa.String(length=16), nullable=False),
    sa.Column('occurred_at_local', sa.DateTime(), nullable=False),
    sa.Column('severity', sa.SmallInteger(), nullable=True),
    sa.Column('operator_id', sa.Integer(), nullable=True),
    sa.Column('type_surchauffe', sa.Boolean(), nullable=True),
    sa.Column('type_baisse_pression', sa.Boolean(), nullable=True),
    sa.Column('type_vibration', sa.Boolean(), nullable=True),
    sa.Column('type_bruit_mecanique', sa.Boolean(), nullable=True),
    sa.Column('type_surconsommation', sa.Boolean(), nullable=True),
    sa.Column('type_blocage_mecanique', sa.Boolean(), nullable=True),
    sa.Column('type_alarme_capteur', sa.Boolean(), nullable=True),
    sa.Column('type_arret_urgence', sa.Boolean(), nullable=True),
    sa.Column('type_defaut_qualite', sa.Boolean(), nullable=True),
    sa.CheckConstraint('severity BETWEEN 1 AND 5', name='ck_incident_severity'),
    sa.ForeignKeyConstraint(['machine_code'], ['silver.machine.machine_code'], ),
    sa.ForeignKeyConstraint(['operator_id'], ['silver.operator.operator_id'], ),
    sa.PrimaryKeyConstraint('incident_id'),
    schema='silver'
    )
    op.create_table('missing_value',
    sa.Column('missing_id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('silver_run_id', sa.Uuid(), nullable=False),
    sa.Column('entity_table', sa.Text(), nullable=False),
    sa.Column('entity_pk', sa.Text(), nullable=False),
    sa.Column('column_name', sa.Text(), nullable=False),
    sa.Column('batch_id', sa.Uuid(), nullable=False),
    sa.Column('source_record_index', sa.Integer(), nullable=False),
    sa.Column('source_value', sa.Text(), nullable=True),
    sa.Column('cause', sa.Text(), nullable=False),
    sa.Column('cause_detail', sa.Text(), nullable=True),
    sa.Column('decision_status', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
    sa.PrimaryKeyConstraint('missing_id'),
    schema='silver'
    )
    op.create_index('ix_silver_missing_entity', 'missing_value', ['entity_table', 'entity_pk'], unique=False, schema='silver')
    op.create_table('quarantine',
    sa.Column('quarantine_id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('silver_run_id', sa.Uuid(), nullable=False),
    sa.Column('entity_table', sa.Text(), nullable=False),
    sa.Column('batch_id', sa.Uuid(), nullable=False),
    sa.Column('source_record_index', sa.Integer(), nullable=False),
    sa.Column('row_checksum', sa.CHAR(length=64), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('detail', sa.Text(), nullable=True),
    sa.Column('source_values', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
    sa.PrimaryKeyConstraint('quarantine_id'),
    schema='silver'
    )
    op.create_table('ref_shift_hour',
    sa.Column('hour_of_day', sa.SmallInteger(), nullable=False),
    sa.Column('shift_code', sa.String(length=16), nullable=False),
    sa.CheckConstraint('hour_of_day BETWEEN 0 AND 23', name='ck_ref_shift_hour'),
    sa.ForeignKeyConstraint(['shift_code'], ['silver.ref_shift.shift_code'], ),
    sa.PrimaryKeyConstraint('hour_of_day'),
    schema='silver'
    )
    op.create_table('run_batch',
    sa.Column('silver_run_id', sa.Uuid(), nullable=False),
    sa.Column('batch_id', sa.Uuid(), nullable=False),
    sa.Column('bronze_status', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['batch_id'], ['bronze.ingestion_batch.batch_id'], ),
    sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
    sa.PrimaryKeyConstraint('silver_run_id', 'batch_id'),
    schema='silver'
    )
    op.create_table('telemetry',
    sa.Column('telemetry_id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('machine_code', sa.String(length=16), nullable=False),
    sa.Column('observed_at_local', sa.DateTime(), nullable=False),
    sa.Column('temperature_c', sa.Numeric(precision=10, scale=3), nullable=True),
    sa.Column('pressure_bar', sa.Numeric(precision=10, scale=3), nullable=True),
    sa.Column('voltage_mean_v', sa.Numeric(precision=10, scale=3), nullable=True),
    sa.Column('rotation_mean_rpm', sa.Numeric(precision=10, scale=3), nullable=True),
    sa.Column('pieces_produced', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['machine_code'], ['silver.machine.machine_code'], ),
    sa.PrimaryKeyConstraint('telemetry_id'),
    schema='silver'
    )
    op.create_index('ix_silver_telemetry_machine_time', 'telemetry', ['machine_code', 'observed_at_local'], unique=False, schema='silver')
    op.create_table('transformation_log',
    sa.Column('log_id', sa.Integer(), sa.Identity(always=False), nullable=False),
    sa.Column('silver_run_id', sa.Uuid(), nullable=False),
    sa.Column('rule_id', sa.Text(), nullable=False),
    sa.Column('rule_version', sa.Integer(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('bronze_table', sa.Text(), nullable=True),
    sa.Column('silver_table', sa.Text(), nullable=True),
    sa.Column('column_name', sa.Text(), nullable=True),
    sa.Column('rows_in', sa.Integer(), nullable=False),
    sa.Column('rows_changed', sa.Integer(), nullable=False),
    sa.Column('rows_failed', sa.Integer(), nullable=False),
    sa.Column('rows_flagged', sa.Integer(), nullable=False),
    sa.Column('example_before', sa.Text(), nullable=True),
    sa.Column('example_after', sa.Text(), nullable=True),
    sa.Column('justification', sa.Text(), nullable=False),
    sa.Column('business_validation', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
    sa.PrimaryKeyConstraint('log_id'),
    schema='silver'
    )
    op.create_table('incident_comment',
    sa.Column('incident_id', sa.String(length=16), nullable=False),
    sa.Column('comment', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['incident_id'], ['silver.incident.incident_id'], ),
    sa.PrimaryKeyConstraint('incident_id'),
    schema='silver'
    )
    op.create_table('incident_source',
    sa.Column('batch_id', sa.Uuid(), nullable=False),
    sa.Column('source_record_index', sa.Integer(), nullable=False),
    sa.Column('row_checksum', sa.CHAR(length=64), nullable=False),
    sa.Column('incident_id', sa.String(length=16), nullable=False),
    sa.Column('silver_run_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['batch_id', 'source_record_index'], ['bronze.releves_incidents.batch_id', 'bronze.releves_incidents.source_record_index'], ),
    sa.ForeignKeyConstraint(['incident_id'], ['silver.incident.incident_id'], ),
    sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
    sa.PrimaryKeyConstraint('batch_id', 'source_record_index'),
    schema='silver'
    )
    op.create_index('ix_silver_incident_source_entity', 'incident_source', ['incident_id'], unique=False, schema='silver')
    op.create_table('machine_source',
    sa.Column('batch_id', sa.Uuid(), nullable=False),
    sa.Column('source_record_index', sa.Integer(), nullable=False),
    sa.Column('row_checksum', sa.CHAR(length=64), nullable=False),
    sa.Column('machine_code', sa.String(length=16), nullable=False),
    sa.Column('silver_run_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['batch_id', 'source_record_index'], ['bronze.machine.batch_id', 'bronze.machine.source_record_index'], ),
    sa.ForeignKeyConstraint(['machine_code'], ['silver.machine.machine_code'], ),
    sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
    sa.PrimaryKeyConstraint('batch_id', 'source_record_index'),
    schema='silver'
    )
    op.create_index('ix_silver_machine_source_entity', 'machine_source', ['machine_code'], unique=False, schema='silver')
    op.create_table('maintenance',
    sa.Column('maintenance_id', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('machine_code', sa.String(length=16), nullable=False),
    sa.Column('maintenance_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('maintenance_type', sa.String(length=16), nullable=False),
    sa.Column('component', sa.String(length=64), nullable=True),
    sa.Column('related_incident_id', sa.String(length=16), nullable=True),
    sa.Column('duration_hours', sa.Numeric(precision=6, scale=2), nullable=True),
    sa.ForeignKeyConstraint(['machine_code'], ['silver.machine.machine_code'], ),
    sa.ForeignKeyConstraint(['maintenance_type'], ['silver.ref_maintenance_type.maintenance_type'], ),
    sa.ForeignKeyConstraint(['related_incident_id'], ['silver.incident.incident_id'], ),
    sa.PrimaryKeyConstraint('maintenance_id'),
    schema='silver'
    )
    op.create_table('telemetry_source',
    sa.Column('batch_id', sa.Uuid(), nullable=False),
    sa.Column('source_record_index', sa.Integer(), nullable=False),
    sa.Column('row_checksum', sa.CHAR(length=64), nullable=False),
    sa.Column('telemetry_id', sa.BigInteger(), nullable=False),
    sa.Column('silver_run_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['batch_id', 'source_record_index'], ['bronze.telemetry.batch_id', 'bronze.telemetry.source_record_index'], ),
    sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
    sa.ForeignKeyConstraint(['telemetry_id'], ['silver.telemetry.telemetry_id'], ),
    sa.PrimaryKeyConstraint('batch_id', 'source_record_index'),
    schema='silver'
    )
    op.create_index('ix_silver_telemetry_source_entity', 'telemetry_source', ['telemetry_id'], unique=False, schema='silver')
    op.create_table('maintenance_source',
    sa.Column('batch_id', sa.Uuid(), nullable=False),
    sa.Column('source_record_index', sa.Integer(), nullable=False),
    sa.Column('row_checksum', sa.CHAR(length=64), nullable=False),
    sa.Column('maintenance_id', sa.Integer(), nullable=False),
    sa.Column('silver_run_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['batch_id', 'source_record_index'], ['bronze.maintenance.batch_id', 'bronze.maintenance.source_record_index'], ),
    sa.ForeignKeyConstraint(['maintenance_id'], ['silver.maintenance.maintenance_id'], ),
    sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
    sa.PrimaryKeyConstraint('batch_id', 'source_record_index'),
    schema='silver'
    )
    op.create_index('ix_silver_maintenance_source_entity', 'maintenance_source', ['maintenance_id'], unique=False, schema='silver')
    for name, select in VIEWS.items():
        op.execute(f"CREATE VIEW silver.{name} AS {select}")


def downgrade() -> None:
    """Downgrade schema."""
    for name in VIEWS:
        op.execute(f"DROP VIEW IF EXISTS silver.{name}")
    op.drop_index('ix_silver_maintenance_source_entity', table_name='maintenance_source', schema='silver')
    op.drop_table('maintenance_source', schema='silver')
    op.drop_index('ix_silver_telemetry_source_entity', table_name='telemetry_source', schema='silver')
    op.drop_table('telemetry_source', schema='silver')
    op.drop_table('maintenance', schema='silver')
    op.drop_index('ix_silver_machine_source_entity', table_name='machine_source', schema='silver')
    op.drop_table('machine_source', schema='silver')
    op.drop_index('ix_silver_incident_source_entity', table_name='incident_source', schema='silver')
    op.drop_table('incident_source', schema='silver')
    op.drop_table('incident_comment', schema='silver')
    op.drop_table('transformation_log', schema='silver')
    op.drop_index('ix_silver_telemetry_machine_time', table_name='telemetry', schema='silver')
    op.drop_table('telemetry', schema='silver')
    op.drop_table('run_batch', schema='silver')
    op.drop_table('ref_shift_hour', schema='silver')
    op.drop_table('quarantine', schema='silver')
    op.drop_index('ix_silver_missing_entity', table_name='missing_value', schema='silver')
    op.drop_table('missing_value', schema='silver')
    op.drop_table('incident', schema='silver')
    op.drop_index('ix_silver_dedup_source', table_name='dedup_log', schema='silver')
    op.drop_index('ix_silver_dedup_entity', table_name='dedup_log', schema='silver')
    op.drop_table('dedup_log', schema='silver')
    op.drop_table('run', schema='silver')
    op.drop_table('ref_shift', schema='silver')
    op.drop_table('ref_maintenance_type', schema='silver')
    op.drop_table('operator', schema='silver')
    op.drop_table('machine', schema='silver')
    op.execute("DROP SCHEMA IF EXISTS silver")
