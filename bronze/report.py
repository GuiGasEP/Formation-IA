"""Rapport Markdown d'un lot Bronze, calculé sur ce qui est RÉELLEMENT chargé en PostgreSQL.

Usage : `python -m bronze.report [batch_id]` (par défaut : dernier lot).
Les moyennes/médianes ne sont calculées que sur les champs numériques interprétables, en lecture seule :
rien n'est converti ni réécrit en Bronze.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import pandas as pd
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import Engine

from bronze.contract import (
    ARTIFACTS_DIR,
    CHECKSUM_VERSION,
    INFER_VERSION,
    NORMALIZATION_VERSION,
    ORTHOGONAL_SUFFIX,
    SEMANTIC_SUFFIX,
    SENSITIVE_COLUMNS,
    SOURCES,
)
from bronze.models import SOURCE_MODELS, IngestionBatch


def fr_int(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def fr_float(value: float, decimals: int = 3) -> str:
    return f"{value:,.{decimals}f}".replace(",", "\x00").replace(".", ",").replace("\x00", " ")


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


@dataclass
class TableReport:
    table: str
    summary: dict
    pg_count: int
    dictionary: pd.DataFrame
    completeness: list[tuple[int, int]]  # (champs non vides, nombre de lignes)
    chronology: dict[str, tuple[str, str]]
    impossible_conversions: dict[str, int]
    ambiguities: list[str]
    constant_types: bool

    @property
    def consistent(self) -> bool:
        s = self.summary
        return (
            s["rows_read"] == s["rows_inserted"] + s["rows_failed"]
            and self.pg_count == s["rows_inserted"]
            and self.constant_types
        )


@dataclass
class BatchReport:
    batch_id: UUID
    status: str
    started_at: object
    ended_at: object
    total_duration: object
    tables: dict[str, TableReport] = field(default_factory=dict)
    markdown: str = ""


def latest_batch_id(engine: Engine) -> UUID:
    with engine.connect() as connection:
        batch_id = connection.scalar(select(IngestionBatch.batch_id).order_by(IngestionBatch.datetime.desc()).limit(1))
    if batch_id is None:
        raise LookupError("aucun lot dans bronze.ingestion_batch")
    return batch_id


def _numeric_stats(series: pd.Series, orthogonal: str) -> tuple[dict, int]:
    """Statistiques de lecture sur les valeurs présentes ET convertibles ; renvoie aussi les non-convertibles."""
    converted = pd.to_numeric(series, errors="coerce")
    valid = converted.dropna()
    impossible = int(len(series) - len(valid))
    if valid.empty:
        return {}, impossible

    def show(value: float, force_int: bool = False) -> str:
        if (orthogonal == "int" or force_int) and float(value).is_integer():
            return fr_int(int(value))
        return fr_float(float(value))

    return {
        "n": len(valid),
        "min": show(valid.min()),
        "max": show(valid.max()),
        "mean": fr_float(float(valid.mean())),
        "median": show(valid.median()),
    }, impossible


def collect_table(engine: Engine, batch_id: UUID, table: str, summary: dict) -> TableReport:
    spec, model = SOURCES[table], SOURCE_MODELS[table]
    fields = list(spec.fields)

    with engine.connect() as connection:
        pg_count = connection.scalar(select(func.count()).select_from(model).where(model.batch_id == batch_id))
        sql_types = dict(
            connection.execute(
                text("select column_name, upper(data_type) from information_schema.columns where table_schema='bronze' and table_name=:t"),
                {"t": table},
            ).all()
        )
        type_columns = [getattr(model, f"{name}{suffix}") for name in fields for suffix in (ORTHOGONAL_SUFFIX, SEMANTIC_SUFFIX)]
        bounds = connection.execute(
            select(*[func.min(c) for c in type_columns], *[func.max(c) for c in type_columns]).where(model.batch_id == batch_id)
        ).one()
        completeness = connection.execute(
            select(model.completeness_ratio, func.count()).where(model.batch_id == batch_id).group_by(model.completeness_ratio)
        ).all()
        frame = pd.read_sql(
            select(*[getattr(model, name) for name in fields]).where(model.batch_id == batch_id).order_by(model.source_record_index),
            connection,
        )

    half = len(type_columns)
    constant = list(bounds[:half]) == list(bounds[half:])
    types = {name: (bounds[2 * i], bounds[2 * i + 1]) for i, name in enumerate(fields)}
    columns_summary = {c["column"]: c for c in summary.get("columns", [])}

    rows, chronology, impossible_map, ambiguities = [], {}, {}, []
    for name in fields:
        series = frame[name]
        empty_mask = series.isna() | (series == "")
        present = series[~empty_mask]
        orthogonal, semantic = types[name]
        stats: dict = {}
        if orthogonal in ("int", "float"):
            stats, impossible = _numeric_stats(present, orthogonal)
            impossible_map[name] = impossible
        if semantic == "DATETIME" and not present.empty:
            chronology[name] = (present.min(), present.max())
        masked = name in SENSITIVE_COLUMNS
        examples = ", ".join("***" if masked else _cell(v) for v in present.drop_duplicates().head(3))
        rule = columns_summary.get(name, {})
        rows.append(
            {
                "Colonne": name,
                "SQL": sql_types.get(name, "?"),
                "Orthogonal": orthogonal,
                "Sémantique": semantic,
                "Règle": rule.get("rule", "?"),
                "Non vides": int(len(present)),
                "Vides": int(empty_mask.sum()),
                "n converti": stats.get("n"),
                "Min": stats.get("min"),
                "Max": stats.get("max"),
                "Moyenne": stats.get("mean"),
                "Médiane": stats.get("median"),
                "Exemples": examples,
            }
        )
        if rule.get("needs_review"):
            ambiguities.append(f"`{name}` : {rule.get('explanation')} (contre-exemples : {', '.join(rule.get('counterexamples') or ['—'])}). Validation humaine requise.")
        elif rule.get("rule") in ("R9", "R6a", "R4"):
            ambiguities.append(f"`{name}` : {semantic} (règle {rule['rule']}) : {rule.get('explanation')}.")

    n_fields = len(fields)
    return TableReport(
        table=table,
        summary=summary,
        pg_count=int(pg_count),
        dictionary=pd.DataFrame(rows),
        completeness=sorted(((round(float(ratio) * n_fields), int(count)) for ratio, count in completeness), reverse=True),
        chronology=chronology,
        impossible_conversions=impossible_map,
        ambiguities=ambiguities,
        constant_types=constant,
    )


def _render_table(report: TableReport) -> str:
    s = report.summary
    dictionary = report.dictionary
    lines = [
        f"## bronze.{report.table}",
        "",
        f"- Source : `datas/{s['source_file']}`",
        f"- Taille : {fr_int(s['size_bytes'])} octets ; encodage : {s['encoding']} ; SHA-256 du fichier : `{s['file_sha256'][:16]}…`",
        f"- Début / fin (UTC) : {s['started_at']} → {s['ended_at']} ; durée : {fr_float(s['duration_s'])} s",
        f"- Lignes lues : {fr_int(s['rows_read'])} ; champs source : {s['source_fields']}",
        f"- Lignes insérées : {fr_int(s['rows_inserted'])} ; erreurs : {fr_int(s['rows_failed'])}",
        f"- Contrôle : lues = insérées + erreurs → {'OK' if s['rows_read'] == s['rows_inserted'] + s['rows_failed'] else 'ÉCART'} ; "
        f"comptes PostgreSQL pour ce `batch_id` : {fr_int(report.pg_count)} → {'OK' if report.pg_count == s['rows_inserted'] else 'ÉCART'}",
        f"- Paire de types constante sur toutes les lignes : {'oui' if report.constant_types else 'NON'}",
        f"- Règle checksum : SHA-256 / `{CHECKSUM_VERSION}` ; cellules CSV dont le remplissage a été retiré : {fr_int(s['padded_cells_stripped'])}",
        "",
    ]
    headers = list(dictionary.columns)
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join("---" if h in ("Colonne", "SQL", "Orthogonal", "Sémantique", "Règle", "Exemples") else "---:" for h in headers) + " |")
    for _, row in dictionary.iterrows():
        cells = [
            "—" if pd.isna(v) else (fr_int(int(v)) if h in ("Non vides", "Vides", "n converti") else _cell(v))
            for h, v in zip(headers, row)
        ]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")

    full = next((count for k, count in report.completeness if k == s["source_fields"]), 0)
    parts = ", ".join(f"{fr_int(count)} à {k}/{s['source_fields']}" for k, count in report.completeness)
    lines.append(f"Complétude : {parts}. Lignes comportant au moins un champ vide : {fr_int(report.pg_count - full)}.")
    impossible = {k: v for k, v in report.impossible_conversions.items() if v}
    lines.append(
        "Conversions numériques impossibles (valeurs présentes mais non convertibles) : "
        + (", ".join(f"{k} = {v}" for k, v in impossible.items()) if impossible else "aucune")
        + "."
    )
    for name, (low, high) in report.chronology.items():
        lines.append(f"Bornes chronologiques de `{name}` : {low} → {high} (fuseau non garanti par la source, texte non converti).")
    if report.ambiguities:
        lines += ["", "Hypothèses et ambiguïtés :"] + [f"- {item}" for item in report.ambiguities]
    if s.get("warnings"):
        lines += [""] + [f"> Avertissement : {w}" for w in s["warnings"]]
    return "\n".join(lines) + "\n"


def build_report(engine: Engine, batch_id: UUID) -> BatchReport:
    with engine.connect() as connection:
        batch = connection.execute(select(IngestionBatch).where(IngestionBatch.batch_id == batch_id)).one_or_none()
    if batch is None:
        raise LookupError(f"lot inconnu : {batch_id}")
    summary = json.loads(batch.sources_summary or "{}")
    report = BatchReport(batch_id, batch.status, batch.datetime, batch.ended_at, batch.total_duration)
    for table in SOURCES:
        if table in summary:
            report.tables[table] = collect_table(engine, batch_id, table, summary[table])

    header = [
        f"# Rapport Bronze : lot `{batch_id}`",
        "",
        f"- Statut du lot : **{batch.status}**",
        f"- Début (UTC) : {batch.datetime} ; fin : {batch.ended_at} ; durée totale : {fr_float(float(batch.total_duration or 0))} s",
        f"- Conventions : checksum `{CHECKSUM_VERSION}` ; règles de typage `{INFER_VERSION}` ; normalisation CSV `{NORMALIZATION_VERSION}`",
        "- Les types orthogonaux et sémantiques sont des **hypothèses documentées** (règles explicables, contrôlées sur toutes les valeurs non vides) : aucune valeur source n'est convertie. Ils ne constituent pas un fait métier établi.",
        "- Absence : seuls `NULL` SQL et la chaîne vide comptent comme vides ; `NA`, `0` et `NULL` (texte) restent présents.",
        f"- `{NORMALIZATION_VERSION}` : les CSV sont alignés avec des espaces de remplissage ; ces espaces de bord de cellule sont retirés avant checksum, complétude et stockage (une cellule remplie d'espaces devient `\"\"`).",
        "",
        "## Synthèse des contrôles",
        "",
        "| Table | Lues | Insérées | Erreurs | Comptes PostgreSQL | Cohérent |",
        "| --- | ---: | ---: | ---: | ---: | :---: |",
    ]
    for table, t in report.tables.items():
        s = t.summary
        header.append(
            f"| bronze.{table} | {fr_int(s['rows_read'])} | {fr_int(s['rows_inserted'])} | {fr_int(s['rows_failed'])} | {fr_int(t.pg_count)} | {'oui' if t.consistent else 'NON'} |"
        )
    total = sum(t.pg_count for t in report.tables.values())
    header += ["", f"Total des lignes Bronze pour ce lot : **{fr_int(total)}**.", ""]
    report.markdown = "\n".join(header) + "\n" + "\n".join(_render_table(t) for t in report.tables.values())
    return report


def write_report(engine: Engine, batch_id: UUID) -> tuple[Path, BatchReport]:
    report = build_report(engine, batch_id)
    path = ARTIFACTS_DIR / f"rapport_{batch_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report.markdown, encoding="utf-8")
    return path, report


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    engine = create_engine(os.environ["DATABASE_URL"])
    batch_id = UUID(argv[0]) if argv else latest_batch_id(engine)
    path, report = write_report(engine, batch_id)
    print(f"Rapport écrit : {path} (statut {report.status})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
