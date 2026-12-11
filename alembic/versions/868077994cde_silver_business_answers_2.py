"""silver business answers 2

Revision ID: 868077994cde
Revises: f5d5cb3923d1
Create Date: 2026-12-11 15:58:00.000000

Réponses du métier de 15 h 50 (voir pitchs/sp1-tp2-reponses-metier.md) :

- Q15 : pas de plafond de durée du report -> `imputation_decision.max_gap_hours` devient NULLABLE (NULL = aucun
        plafond).
- Q11 (précision) : une machine à l'arrêt (en maintenance ou production à 0) n'est pas estimée -> table
        `imputation_skip` (chaque absence volontairement non estimée, avec sa raison).
- Q16 : un arrêt non planifié est une intervention réactive -> vue `v_arret_non_planifie`.
- La vue `v_telemetry_completee` expose aussi les indicateurs d'arrêt (production nulle, en maintenance).
- Le Bronze n'est pas touché.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '868077994cde'
down_revision: Union[str, Sequence[str], None] = 'f5d5cb3923d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

IN_MAINTENANCE = """
    EXISTS (
        SELECT 1 FROM silver.maintenance AS m
        WHERE m.machine_code = t.machine_code
          AND t.observed_at >= m.maintenance_at
          AND t.observed_at < m.maintenance_at + make_interval(secs => (m.duration_hours * 3600)::float8)
    )
"""

# Copie volontaire des vues à cette date (une migration ne dépend pas du code applicatif).
COMPLETEE_V3 = f"""
    SELECT c.*, (c.production_nulle OR c.en_maintenance) AS machine_a_l_arret
    FROM (
        SELECT t.telemetry_id, t.machine_code, t.observed_at,
               COALESCE(t.temperature_c, et.estimated_value) AS temperature_c,
               (t.temperature_c IS NULL) AS temperature_c_was_missing,
               COALESCE(t.pressure_bar, ep.estimated_value) AS pressure_bar,
               (t.pressure_bar IS NULL) AS pressure_bar_was_missing,
               t.voltage_mean_v,
               COALESCE(t.rotation_mean_rpm, er.estimated_value) AS rotation_mean_rpm,
               (t.rotation_mean_rpm IS NULL) AS rotation_mean_rpm_was_missing,
               t.pieces_produced,
               COALESCE(t.pieces_produced = 0, false) AS production_nulle,
               {IN_MAINTENANCE} AS en_maintenance
        FROM silver.v_telemetry_publiee AS t
        LEFT JOIN silver.measurement_estimate AS et ON et.telemetry_id = t.telemetry_id AND et.variable = 'temperature_c'
        LEFT JOIN silver.measurement_estimate AS ep ON ep.telemetry_id = t.telemetry_id AND ep.variable = 'pressure_bar'
        LEFT JOIN silver.measurement_estimate AS er ON er.telemetry_id = t.telemetry_id AND er.variable = 'rotation_mean_rpm'
    ) AS c
"""

COMPLETEE_V2 = """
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
"""

# Q16 : arrêt machine non planifié = intervention réactive. Aucun label : une vue d'événements.
ARRET_NON_PLANIFIE = """
    SELECT m.maintenance_id, m.machine_code,
           m.maintenance_at AS debut_intervention,
           m.maintenance_at + make_interval(secs => (m.duration_hours * 3600)::float8) AS fin_intervention,
           m.duration_hours, m.related_incident_id, i.occurred_at AS incident_at, i.severity AS incident_severity
    FROM silver.maintenance AS m
    LEFT JOIN silver.incident AS i ON i.incident_id = m.related_incident_id
    WHERE m.maintenance_type = 'reactive'
"""


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("DROP VIEW IF EXISTS silver.v_telemetry_completee")

    op.alter_column('imputation_decision', 'max_gap_hours', existing_type=sa.Numeric(precision=8, scale=2),
                    nullable=True, schema='silver')
    op.create_table('imputation_skip',
        sa.Column('telemetry_id', sa.BigInteger(), nullable=False),
        sa.Column('variable', sa.Text(), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('rule_id', sa.Text(), nullable=False),
        sa.Column('rule_version', sa.Integer(), nullable=False),
        sa.Column('evidence', sa.Text(), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('silver_run_id', sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(['silver_run_id'], ['silver.run.silver_run_id'], ),
        sa.ForeignKeyConstraint(['telemetry_id'], ['silver.telemetry.telemetry_id'], ),
        sa.PrimaryKeyConstraint('telemetry_id', 'variable'),
        schema='silver',
    )

    op.execute(f"CREATE VIEW silver.v_telemetry_completee AS {COMPLETEE_V3}")
    op.execute(f"CREATE VIEW silver.v_arret_non_planifie AS {ARRET_NON_PLANIFIE}")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP VIEW IF EXISTS silver.v_arret_non_planifie")
    op.execute("DROP VIEW IF EXISTS silver.v_telemetry_completee")
    op.drop_table('imputation_skip', schema='silver')
    op.execute("UPDATE silver.imputation_decision SET max_gap_hours = 24 WHERE max_gap_hours IS NULL")
    op.alter_column('imputation_decision', 'max_gap_hours', existing_type=sa.Numeric(precision=8, scale=2),
                    nullable=False, schema='silver')
    op.execute(f"CREATE VIEW silver.v_telemetry_completee AS {COMPLETEE_V2}")
