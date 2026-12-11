"""silver business answers 3

Revision ID: 3c9a41e7b2d5
Revises: 868077994cde
Create Date: 2026-12-11 16:10:00.000000

Réponses du métier de 16 h (voir pitchs/sp1-tp2-reponses-metier.md) :

- Q14 : PERSONNE ne lit `silver.operator` ni `silver.incident_comment` -> aucun privilège pour PUBLIC, sécurité au
        niveau des lignes (RLS) activée ET forcée, sans aucune politique de lecture : toute lecture renvoie 0 ligne.
        Le pipeline y écrit seulement (politique d'insertion). Un superutilisateur PostgreSQL contourne toujours la
        RLS : voir la règle R32 pour cette limite.
- Q17 : la date d'un arrêt non planifié est le début de l'INCIDENT lié -> la vue `v_arret_non_planifie` expose
        `debut_arret` (au lieu de `incident_at`) en plus des dates d'intervention.
- Q18 : aucune modification de schéma (règle de configuration).
- Le Bronze n'est pas touché.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '3c9a41e7b2d5'
down_revision: Union[str, Sequence[str], None] = '868077994cde'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Tables dont personne ne doit lire le contenu (Q14).
PRIVATE_TABLES = ("operator", "incident_comment")

ARRET_V4 = """
    SELECT m.maintenance_id, m.machine_code,
           i.occurred_at AS debut_arret,
           m.maintenance_at AS debut_intervention,
           m.maintenance_at + make_interval(secs => (m.duration_hours * 3600)::float8) AS fin_intervention,
           m.duration_hours, m.related_incident_id, i.severity AS incident_severity
    FROM silver.maintenance AS m
    LEFT JOIN silver.incident AS i ON i.incident_id = m.related_incident_id
    WHERE m.maintenance_type = 'reactive'
"""

ARRET_V3 = """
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
    op.execute("DROP VIEW IF EXISTS silver.v_arret_non_planifie")
    op.execute(f"CREATE VIEW silver.v_arret_non_planifie AS {ARRET_V4}")

    for table in PRIVATE_TABLES:
        op.execute(f"REVOKE ALL ON silver.{table} FROM PUBLIC")
        op.execute(f"ALTER TABLE silver.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE silver.{table} FORCE ROW LEVEL SECURITY")
        # Aucune politique SELECT / UPDATE / DELETE : personne ne lit, personne ne modifie. Écriture seule (pipeline).
        op.execute(f"CREATE POLICY pipeline_insert_only ON silver.{table} FOR INSERT WITH CHECK (true)")


def downgrade() -> None:
    """Downgrade schema."""
    for table in PRIVATE_TABLES:
        op.execute(f"DROP POLICY IF EXISTS pipeline_insert_only ON silver.{table}")
        op.execute(f"ALTER TABLE silver.{table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE silver.{table} DISABLE ROW LEVEL SECURITY")

    op.execute("DROP VIEW IF EXISTS silver.v_arret_non_planifie")
    op.execute(f"CREATE VIEW silver.v_arret_non_planifie AS {ARRET_V3}")
