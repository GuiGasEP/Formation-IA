"""silver business answers

Revision ID: f5d5cb3923d1
Revises: 85c1a1c8d269
Create Date: 2026-12-11 15:10:47.803264

Réponses du métier du 11 décembre (voir pitchs/sp1-tp2-reponses-metier.md). Brouillon autogénéré puis RÉÉCRIT
à la main : l'autogénération voit un renommage comme « supprimer + ajouter » et perdrait les données.

- Q2  : heures en UTC -> `telemetry.observed_at_local` et `incident.occurred_at_local` deviennent
        `observed_at` / `occurred_at` en TIMESTAMPTZ (renommage + conversion `AT TIME ZONE 'UTC'`).
- Q3  : la machine d'une intervention liée est celle de l'incident -> `UNIQUE (incident_id, machine_code)` sur
        incident + clé étrangère COMPOSITE (related_incident_id, machine_code) sur maintenance. Les lignes
        existantes sont alignées avant de poser la clé.
- Q8  : le libellé est saisi à la main -> colonne `maintenance.description` (nullable ; rechargée par le build).
- Q1/Q11 : tables `value_override` (valeurs modifiées par décision métier), `imputation_decision` et
        `measurement_estimate` (temps B : estimations séparées des mesures).
- Vues recréées (elles dépendent des colonnes modifiées) + `v_telemetry_completee`.
- Le Bronze n'est pas touché.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'f5d5cb3923d1'
down_revision: Union[str, Sequence[str], None] = '85c1a1c8d269'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Dans l'ordre de SUPPRESSION : une vue ne se supprime qu'après celles qui en dépendent (completee -> publiee).
VIEW_NAMES = ("v_telemetry_completee", "v_telemetry_publiee", "v_maintenance", "v_incident")

# Copie volontaire des vues à cette date (une migration ne dépend pas du code applicatif).
VIEWS_V2 = {
    "v_incident": """
        SELECT i.*, rsh.shift_code AS shift
        FROM silver.incident AS i
        JOIN silver.ref_shift_hour AS rsh
          ON rsh.hour_of_day = EXTRACT(HOUR FROM i.occurred_at AT TIME ZONE 'UTC')::smallint
    """,
    "v_maintenance": """
        SELECT m.*, rmt.action_type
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
    # Mesure observée, sinon estimation (temps B) ; `*_was_missing` indique ce qui a été estimé.
    "v_telemetry_completee": """
        SELECT t.telemetry_id, t.machine_code, t.observed_at,
               COALESCE(t.temperature_c, et.estimated_value) AS temperature_c,
               (t.temperature_c IS NULL) AS temperature_c_was_missing,
               COALESCE(t.pressure_bar, ep.estimated_value) AS pressure_bar,
               (t.pressure_bar IS NULL) AS pressure_bar_was_missing,
               t.voltage_mean_v,
               COALESCE(t.rotation_mean_rpm, er.estimated_value) AS rotation_mean_rpm,
               (t.rotation_mean_rpm IS NULL) AS rotation_mean_rpm_was_missing,
               t.pieces_produced
        FROM silver.v_telemetry_publiee AS t
        LEFT JOIN silver.measurement_estimate AS et ON et.telemetry_id = t.telemetry_id AND et.variable = 'temperature_c'
        LEFT JOIN silver.measurement_estimate AS ep ON ep.telemetry_id = t.telemetry_id AND ep.variable = 'pressure_bar'
        LEFT JOIN silver.measurement_estimate AS er ON er.telemetry_id = t.telemetry_id AND er.variable = 'rotation_mean_rpm'
    """,
}

VIEWS_V1 = {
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
    "v_telemetry_publiee": VIEWS_V2["v_telemetry_publiee"],
}


def upgrade() -> None:
    """Upgrade schema."""
    for name in VIEW_NAMES:
        op.execute(f"DROP VIEW IF EXISTS silver.{name}")

    # Q2 : UTC. Les valeurs existantes sont lues comme de l'UTC (c'est la règle métier).
    op.alter_column('telemetry', 'observed_at_local', new_column_name='observed_at', schema='silver')
    op.execute("ALTER TABLE silver.telemetry ALTER COLUMN observed_at TYPE timestamptz USING observed_at AT TIME ZONE 'UTC'")
    op.alter_column('incident', 'occurred_at_local', new_column_name='occurred_at', schema='silver')
    op.execute("ALTER TABLE silver.incident ALTER COLUMN occurred_at TYPE timestamptz USING occurred_at AT TIME ZONE 'UTC'")

    # Q3 : l'incident est la source de vérité de la machine.
    op.create_unique_constraint('uq_incident_id_machine', 'incident', ['incident_id', 'machine_code'], schema='silver')
    op.add_column('maintenance', sa.Column('description', sa.Text(), nullable=True), schema='silver')  # Q8
    op.drop_constraint('maintenance_related_incident_id_fkey', 'maintenance', type_='foreignkey', schema='silver')
    op.execute("""
        UPDATE silver.maintenance AS m SET machine_code = i.machine_code
        FROM silver.incident AS i
        WHERE i.incident_id = m.related_incident_id AND m.machine_code <> i.machine_code
    """)
    op.create_foreign_key(
        'fk_maintenance_incident_machine', 'maintenance', 'incident',
        ['related_incident_id', 'machine_code'], ['incident_id', 'machine_code'],
        source_schema='silver', referent_schema='silver',
    )

    op.create_table('value_override',
        sa.Column('override_id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('silver_run_id', sa.Uuid(), nullable=False),
        sa.Column('rule_id', sa.Text(), nullable=False),
        sa.Column('rule_version', sa.Integer(), nullable=False),
        sa.Column('entity_table', sa.Text(), nullable=False),
        sa.Column('entity_pk', sa.Text(), nullable=False),
        sa.Column('column_name', sa.Text(), nullable=False),
        sa.Column('source_value', sa.Text(), nullable=True),
        sa.Column('silver_value', sa.Text(), nullable=True),
        sa.Column('batch_id', sa.Uuid(), nullable=False),
        sa.Column('source_record_index', sa.Integer(), nullable=False),
        sa.Column('justification', sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
        sa.PrimaryKeyConstraint('override_id'),
        schema='silver',
    )
    op.create_index('ix_silver_override_entity', 'value_override', ['entity_table', 'entity_pk'], unique=False, schema='silver')

    op.create_table('imputation_decision',
        sa.Column('variable', sa.Text(), nullable=False),
        sa.Column('usage', sa.Text(), nullable=False),
        sa.Column('method', sa.Text(), nullable=False),
        sa.Column('max_gap_hours', sa.Numeric(precision=8, scale=2), nullable=False),
        sa.Column('rule_id', sa.Text(), nullable=False),
        sa.Column('rule_version', sa.Integer(), nullable=False),
        sa.Column('source_question', sa.Text(), nullable=False),
        sa.Column('method_status', sa.Text(), nullable=False),
        sa.Column('max_gap_status', sa.Text(), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('silver_run_id', sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
        sa.PrimaryKeyConstraint('variable'),
        schema='silver',
    )
    op.create_table('measurement_estimate',
        sa.Column('telemetry_id', sa.BigInteger(), nullable=False),
        sa.Column('variable', sa.Text(), nullable=False),
        sa.Column('estimated_value', sa.Numeric(precision=10, scale=3), nullable=False),
        sa.Column('method', sa.Text(), nullable=False),
        sa.Column('rule_id', sa.Text(), nullable=False),
        sa.Column('rule_version', sa.Integer(), nullable=False),
        sa.Column('source_telemetry_id', sa.BigInteger(), nullable=False),
        sa.Column('gap_hours', sa.Numeric(precision=8, scale=2), nullable=False),
        sa.Column('was_missing', sa.Boolean(), nullable=False),
        sa.Column('evidence', sa.Text(), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('silver_run_id', sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
        sa.ForeignKeyConstraint(['source_telemetry_id'], ['silver.telemetry.telemetry_id'], ),
        sa.ForeignKeyConstraint(['telemetry_id'], ['silver.telemetry.telemetry_id'], ),
        sa.PrimaryKeyConstraint('telemetry_id', 'variable'),
        schema='silver',
    )
    op.create_index('ix_silver_estimate_source', 'measurement_estimate', ['source_telemetry_id'], unique=False, schema='silver')

    for name in reversed(VIEW_NAMES):
        op.execute(f"CREATE VIEW silver.{name} AS {VIEWS_V2[name]}")


def downgrade() -> None:
    """Downgrade schema."""
    for name in VIEW_NAMES:
        op.execute(f"DROP VIEW IF EXISTS silver.{name}")

    op.drop_index('ix_silver_estimate_source', table_name='measurement_estimate', schema='silver')
    op.drop_table('measurement_estimate', schema='silver')
    op.drop_table('imputation_decision', schema='silver')
    op.drop_index('ix_silver_override_entity', table_name='value_override', schema='silver')
    op.drop_table('value_override', schema='silver')

    op.drop_constraint('fk_maintenance_incident_machine', 'maintenance', type_='foreignkey', schema='silver')
    op.create_foreign_key(
        'maintenance_related_incident_id_fkey', 'maintenance', 'incident',
        ['related_incident_id'], ['incident_id'], source_schema='silver', referent_schema='silver',
    )
    op.drop_column('maintenance', 'description', schema='silver')
    op.drop_constraint('uq_incident_id_machine', 'incident', type_='unique', schema='silver')

    op.execute("ALTER TABLE silver.incident ALTER COLUMN occurred_at TYPE timestamp USING occurred_at AT TIME ZONE 'UTC'")
    op.alter_column('incident', 'occurred_at', new_column_name='occurred_at_local', schema='silver')
    op.execute("ALTER TABLE silver.telemetry ALTER COLUMN observed_at TYPE timestamp USING observed_at AT TIME ZONE 'UTC'")
    op.alter_column('telemetry', 'observed_at', new_column_name='observed_at_local', schema='silver')

    for name, select in VIEWS_V1.items():
        op.execute(f"CREATE VIEW silver.{name} AS {select}")
