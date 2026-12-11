"""Contrat du Silver : chemins, versions, chargement de `config/silver/rules.yml`."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RULES_PATH = PROJECT_ROOT / "config" / "silver" / "rules.yml"
ARTIFACTS_DIR = PROJECT_ROOT / "artifacts" / "silver"

SCHEMA = "silver"
BRONZE_SCHEMA = "bronze"
LOAD_CHUNK = 10_000

# Statuts de lot Bronze (bronze.ingestion_batch.status).
ADMISSIBLE_STATUS = "SUCCEEDED"
PARTIAL_STATUS = "PARTIAL"

# Décisions du registre de déduplication.
DECISION_COPY = "ABSORBE_COPIE"
DECISION_SUPERSEDED = "ABSORBE_REMPLACE"
DECISION_PENDING = "EN_ATTENTE"
DECISION_CONSOLIDATED = "CONSOLIDE"

# Causes d'une valeur NULL en Silver.
CAUSE_EMPTY = "CSV_VIDE"
CAUSE_SQL_NULL = "NULL_SQL"
CAUSE_FAILED = "ECHEC_CONVERSION"
CAUSE_ORPHAN = "ORPHELIN_FK"


@dataclass(frozen=True)
class Rule:
    id: str
    version: int
    kind: str
    justification: str
    validation: str


@dataclass(frozen=True)
class Rules:
    version: str
    policies: dict[str, Any]
    shift_hours: dict[str, list[int]]
    maintenance_types: dict[str, str]
    description_templates: dict[str, str]
    domains: dict[str, list[Any]]
    imputation: dict[str, Any]
    rules: dict[str, Rule]

    def rule(self, rule_id: str) -> Rule:
        return self.rules[rule_id]

    def open_validations(self) -> list[str]:
        """Règles dont la validation métier est encore attendue."""
        return sorted(r.id for r in self.rules.values() if r.validation == "A_CONFIRMER")

    def publication_status(self) -> str:
        """PUBLIE seulement quand plus aucune règle n'attend une validation métier, sinon EN_REVUE."""
        return "EN_REVUE" if self.open_validations() else "PUBLIE"

    def hour_to_shift(self) -> dict[int, str]:
        mapping: dict[int, str] = {}
        for shift, hours in self.shift_hours.items():
            for hour in hours:
                if hour in mapping:
                    raise ValueError(f"heure {hour} affectée à deux équipes")
                mapping[hour] = shift
        if sorted(mapping) != list(range(24)):
            raise ValueError("shift_hours doit couvrir exactement les 24 heures")
        return mapping


def load_rules(path: Path = RULES_PATH) -> Rules:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    rules = {
        r["id"]: Rule(r["id"], int(r["version"]), r["kind"], " ".join(r["justification"].split()), r["validation"])
        for r in raw["rules"]
    }
    return Rules(
        version=raw["version"],
        policies=raw["policies"],
        shift_hours=raw["shift_hours"],
        maintenance_types=raw["maintenance_types"],
        description_templates=raw["description_templates"],
        domains=raw["domains"],
        imputation=raw["imputation"],
        rules=rules,
    )


def code_version() -> str:
    """Commit Git court (suffixe `+dirty` si l'arbre de travail est modifié), sinon `unknown`."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()

    try:
        return git("rev-parse", "--short", "HEAD") + ("+dirty" if git("status", "--porcelain") else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
