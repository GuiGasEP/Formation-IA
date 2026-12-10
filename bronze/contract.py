"""Contrat des sources Bronze : fichiers, champs, volumes attendus et versions des règles."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATAS_DIR = PROJECT_ROOT / "datas"
ARTIFACTS_DIR = PROJECT_ROOT / "artifacts" / "bronze"

SCHEMA = "bronze"
BATCH_SIZE = 1_000

# Versions des conventions, rappelées dans le rapport.
CHECKSUM_VERSION = "json-values-v1"
INFER_VERSION = "infer-rules-v1"
NORMALIZATION_VERSION = "csv-padding-strip-v1"

# Noms réservés aux colonnes techniques et suffixes des colonnes de types.
TECHNICAL_COLUMNS = ("batch_id", "source_record_index", "row_checksum", "completeness_ratio")
ORTHOGONAL_SUFFIX = "__orthogonal"
SEMANTIC_SUFFIX = "__semantic"

# Colonnes dont les exemples ne doivent jamais apparaître en clair dans un rapport.
SENSITIVE_COLUMNS = frozenset({"operator_name", "operator_badge", "comment"})


@dataclass(frozen=True)
class SourceSpec:
    """Une source logique = une table Bronze."""

    table: str
    kind: str  # "csv" ou "sql"
    filenames: tuple[str, ...]  # le premier fichier existant est utilisé
    fields: tuple[str, ...]  # champs source, dans l'ordre
    expected_rows: int
    sql_table: str | None = None  # table visée par les INSERT du fichier SQL

    def default_path(self) -> Path:
        for name in self.filenames:
            candidate = DATAS_DIR / name
            if candidate.exists():
                return candidate
        return DATAS_DIR / self.filenames[0]


TELEMETRY = SourceSpec(
    table="telemetry",
    kind="csv",
    filenames=("telemetry.csv",),
    fields=(
        "machine_id",
        "timestamp",
        "temperature_c",
        "pressure_bar",
        "voltage_mean_v",
        "rotation_mean_rpm",
        "pieces_produced",
    ),
    expected_rows=135_626,
)

RELEVES_INCIDENTS = SourceSpec(
    table="releves_incidents",
    kind="csv",
    filenames=("releves_incidents.csv",),
    fields=(
        "incident_id",
        "date",
        "time",
        "operator_name",
        "machine_id",
        "severity",
        "operator_badge",
        "comment",
        "shift",
        "type_surchauffe",
        "type_baisse_pression",
        "type_vibration",
        "type_bruit_mecanique",
        "type_surconsommation",
        "type_blocage_mecanique",
        "type_alarme_capteur",
        "type_arret_urgence",
        "type_defaut_qualite",
    ),
    expected_rows=1_245,
)

# Colonnes présentes dans les INSERT : created_at / updated_at (DDL) ne sont pas des valeurs source.
MACHINE = SourceSpec(
    table="machine",
    kind="sql",
    filenames=("machine.sql", "machine.sql.txt"),
    fields=(
        "machine_code",
        "commissioning_date",
        "max_daily_capacity",
        "max_hourly_capacity_pieces",
        "model",
        "production_line",
        "location",
        "criticality",
    ),
    expected_rows=15,
    sql_table="machine",
)

MAINTENANCE = SourceSpec(
    table="maintenance",
    kind="sql",
    filenames=("machine.sql", "machine.sql.txt"),
    fields=(
        "maintenance_id",
        "machine_code",
        "maintenance_at",
        "maintenance_type",
        "action_type",
        "component",
        "description",
        "related_incident_id",
        "duration_hours",
    ),
    expected_rows=115,
    sql_table="maintenance",
)

SOURCES: dict[str, SourceSpec] = {
    spec.table: spec for spec in (TELEMETRY, RELEVES_INCIDENTS, MACHINE, MAINTENANCE)
}
