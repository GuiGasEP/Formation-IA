"""Ingestion Bronze : fichiers -> tables PostgreSQL, un lot (`batch_id`) par exécution.

Frontières de transaction
-------------------------
* Le registre `ingestion_batch` (statut RUNNING) est validé AVANT toute ligne, pour satisfaire les clés étrangères.
* Chaque paquet de 1 000 lignes a sa propre `Session` et sa propre transaction : un échec n'annule que ce paquet.
* Après un échec, le paquet est rejoué ligne à ligne : chaque ligne est dans un SAVEPOINT (`begin_nested`),
  seules les lignes fautives sont annulées et journalisées.
* Le statut final n'est jamais SUCCEEDED si une ligne lue n'est ni insérée ni enregistrée comme erreur.

Usage : `python -m bronze.ingest [--check]` (`--check` lit et valide sans rien écrire).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session

from bronze.contract import (
    ARTIFACTS_DIR,
    BATCH_SIZE,
    CHECKSUM_VERSION,
    INFER_VERSION,
    NORMALIZATION_VERSION,
    ORTHOGONAL_SUFFIX,
    SEMANTIC_SUFFIX,
    SENSITIVE_COLUMNS,
    SOURCES,
    SourceSpec,
)
from bronze.infer import ColumnInference, ColumnProfile, checksum_row, completeness, infer_column
from bronze.models import SOURCE_MODELS, IngestionBatch
from bronze.sources import SourceError, describe_file, iter_records


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


@dataclass
class SourceStats:
    table: str
    source_file: str = ""
    size_bytes: int = 0
    encoding: str = ""
    sha256: str = ""
    started_at: dt.datetime | None = None
    ended_at: dt.datetime | None = None
    duration_s: float = 0.0
    rows_read: int = 0
    rows_inserted: int = 0  # en mode --check : lignes valides qui seraient insérées
    rows_failed: int = 0
    fields: int = 0
    expected_rows: int = 0
    padded_cells: int = 0
    status: str = "PENDING"
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    error_categories: Counter[str] = field(default_factory=Counter)
    columns: list[dict] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "source_file": self.source_file,
            "size_bytes": self.size_bytes,
            "encoding": self.encoding,
            "file_sha256": self.sha256,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
            "duration_s": round(self.duration_s, 3),
            "rows_read": self.rows_read,
            "rows_inserted": self.rows_inserted,
            "rows_failed": self.rows_failed,
            "source_fields": self.fields,
            "expected_rows": self.expected_rows,
            "padded_cells_stripped": self.padded_cells,
            "status": self.status,
            "error": self.error,
            "warnings": self.warnings,
            "error_categories": dict(self.error_categories),
            "versions": {
                "checksum": CHECKSUM_VERSION,
                "inference": INFER_VERSION,
                "normalization": NORMALIZATION_VERSION,
            },
            "columns": self.columns,
        }


@dataclass
class IngestionResult:
    batch_id: UUID | None
    status: str
    check_only: bool
    started_at: dt.datetime
    ended_at: dt.datetime
    duration_s: float
    sources: list[SourceStats]
    error_log: Path | None


class ErrorLog:
    """Journal JSONL des lignes en erreur : jamais de mot de passe ni de valeur de champ."""

    def __init__(self, batch_id: UUID) -> None:
        self.path = ARTIFACTS_DIR / f"errors_{batch_id}.jsonl"
        self.batch_id = batch_id
        self._handle = None

    def write(self, *, source: str, table: str, record_index: int, category: str, sqlstate: str | None = None) -> None:
        if self._handle is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self.path.open("w", encoding="utf-8")
        entry = {
            "batch_id": str(self.batch_id),
            "source": source,
            "table": table,
            "source_record_index": record_index,
            "category": category,
            "sqlstate": sqlstate,
        }
        self._handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def close(self) -> Path | None:
        if self._handle is None:
            return None
        self._handle.close()
        return self.path


def _public_inference(inference: ColumnInference) -> dict:
    """Version stockable : les exemples des colonnes sensibles sont masqués."""
    data = inference.as_dict()
    if inference.name in SENSITIVE_COLUMNS:
        data["examples"] = ["***"] * len(data["examples"])
        data["counterexamples"] = ["***"] * len(data["counterexamples"])
    return data


def profile_source(spec: SourceSpec, path: Path) -> tuple[list[ColumnInference], int, int]:
    """Première passe : une hypothèse de type par colonne, contrôlée sur TOUTES les valeurs non vides."""
    profiles = [ColumnProfile(name) for name in spec.fields]
    read = rejected = 0
    for record in iter_records(spec, path):
        read += 1
        if record.values is None:
            rejected += 1
            continue
        for profile, value in zip(profiles, record.values):
            profile.add(value)
    return [infer_column(profile) for profile in profiles], read, rejected


def _error_details(exc: SQLAlchemyError) -> tuple[str, str | None]:
    if isinstance(exc, DBAPIError) and exc.orig is not None:
        return type(exc.orig).__name__, getattr(exc.orig, "sqlstate", None)
    return type(exc).__name__, None


def _insert_chunk(
    engine: Engine,
    spec: SourceSpec,
    batch_id: UUID,
    rows: list[dict],
    stats: SourceStats,
    error_log: ErrorLog,
) -> None:
    model = SOURCE_MODELS[spec.table]
    try:
        with Session(engine) as session:
            session.add_all([model(**row) for row in rows])
            session.commit()
        stats.rows_inserted += len(rows)
        return
    except SQLAlchemyError:
        pass  # la transaction du paquet est annulée en quittant le `with` ; on isole les lignes fautives

    inserted = 0
    failures: list[tuple[int, str, str | None]] = []
    with Session(engine) as session:
        for row in rows:
            try:
                with session.begin_nested():  # SAVEPOINT : n'annule que cette ligne
                    session.add(model(**row))
                    session.flush()
                inserted += 1
            except SQLAlchemyError as exc:
                category, sqlstate = _error_details(exc)
                failures.append((row["source_record_index"], category, sqlstate))
        session.commit()
    stats.rows_inserted += inserted
    for index, category, sqlstate in failures:
        stats.rows_failed += 1
        stats.error_categories[category] += 1
        error_log.write(source=stats.source_file, table=spec.table, record_index=index, category=category, sqlstate=sqlstate)


def _build_row(spec: SourceSpec, batch_id: UUID, index: int, values: list[str | None], inferences: list[ColumnInference]) -> dict:
    row: dict = {
        "batch_id": batch_id,
        "source_record_index": index,
        "row_checksum": checksum_row(values),
        "completeness_ratio": completeness(values),
    }
    for name, value, inference in zip(spec.fields, values, inferences):
        row[name] = value
        row[f"{name}{ORTHOGONAL_SUFFIX}"] = inference.orthogonal
        row[f"{name}{SEMANTIC_SUFFIX}"] = inference.semantic
    return row


def _load_source(
    engine: Engine,
    spec: SourceSpec,
    path: Path,
    batch_id: UUID,
    inferences: list[ColumnInference],
    stats: SourceStats,
    error_log: ErrorLog,
) -> None:
    chunk: list[dict] = []
    for record in iter_records(spec, path):
        stats.rows_read += 1
        stats.padded_cells += record.padded_cells
        if record.values is None:
            stats.rows_failed += 1
            stats.error_categories[record.error or "REJECTED"] += 1
            error_log.write(source=stats.source_file, table=spec.table, record_index=record.index, category=record.error or "REJECTED")
            continue
        chunk.append(_build_row(spec, batch_id, record.index, record.values, inferences))
        if len(chunk) >= BATCH_SIZE:
            _insert_chunk(engine, spec, batch_id, chunk, stats, error_log)
            chunk = []  # libère le paquet
    if chunk:
        _insert_chunk(engine, spec, batch_id, chunk, stats, error_log)

    with Session(engine) as session:
        model = SOURCE_MODELS[spec.table]
        stored = session.scalar(select(func.count()).select_from(model).where(model.batch_id == batch_id))
    if stored != stats.rows_inserted:
        raise RuntimeError(f"{spec.table} : {stored} lignes en base pour {stats.rows_inserted} insertions comptées")


def _source_status(stats: SourceStats) -> str:
    if stats.rows_read != stats.rows_inserted + stats.rows_failed:
        stats.error = f"incohérence : lues={stats.rows_read}, insérées+erreurs={stats.rows_inserted + stats.rows_failed}"
        return "FAILED"
    if stats.rows_failed == 0:
        return "SUCCEEDED"
    return "PARTIAL" if stats.rows_inserted else "FAILED"


def _process_source(
    engine: Engine | None,
    spec: SourceSpec,
    path: Path,
    batch_id: UUID | None,
    check_only: bool,
    error_log: ErrorLog,
) -> SourceStats:
    stats = SourceStats(table=spec.table, source_file=path.name, fields=len(spec.fields), expected_rows=spec.expected_rows)
    stats.started_at = _utcnow()
    start = time.perf_counter()
    try:
        info = describe_file(path)
        stats.size_bytes, stats.encoding, stats.sha256 = info.size_bytes, info.encoding, info.sha256
        inferences, read, rejected = profile_source(spec, path)
        stats.columns = [_public_inference(inference) for inference in inferences]
        if check_only:
            stats.rows_read, stats.rows_failed, stats.rows_inserted = read, rejected, read - rejected
            if rejected:
                stats.error_categories["BAD_WIDTH"] += rejected
        else:
            assert engine is not None and batch_id is not None
            _load_source(engine, spec, path, batch_id, inferences, stats, error_log)
        if stats.rows_read != spec.expected_rows:
            stats.warnings.append(f"{stats.rows_read} lignes lues, {spec.expected_rows} attendues pour les sources de référence")
        stats.status = _source_status(stats)
    except SourceError as exc:
        stats.status, stats.error = "FAILED", str(exc)
    finally:
        stats.ended_at = _utcnow()
        stats.duration_s = time.perf_counter() - start
    return stats


def _overall_status(sources: list[SourceStats]) -> str:
    if all(s.status == "SUCCEEDED" for s in sources):
        return "SUCCEEDED"
    return "PARTIAL" if any(s.rows_inserted > 0 for s in sources) else "FAILED"


def _finalize_batch(engine: Engine, batch_id: UUID, status: str, ended: dt.datetime, duration: float, sources: list[SourceStats]) -> None:
    with Session(engine) as session:
        batch = session.get(IngestionBatch, batch_id)
        batch.status = status
        batch.ended_at = ended
        batch.total_duration = Decimal(f"{duration:.3f}")
        batch.sources_summary = json.dumps({s.table: s.summary() for s in sources}, ensure_ascii=False)
        session.commit()


def run_ingestion(
    engine: Engine | None = None,
    *,
    check_only: bool = False,
    paths: dict[str, Path] | None = None,
) -> IngestionResult:
    """Un `batch_id` neuf par exécution ; rejouer ne remplace jamais un lot existant."""
    paths = paths or {}
    started = _utcnow()
    start = time.perf_counter()
    batch_id = None if check_only else uuid4()
    if not check_only:
        engine = engine or create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
        with Session(engine) as session:
            session.add(IngestionBatch(batch_id=batch_id, datetime=started, status="RUNNING"))
            session.commit()

    error_log = ErrorLog(batch_id or UUID(int=0))
    sources: list[SourceStats] = []
    status = "FAILED"
    try:
        for spec in SOURCES.values():
            sources.append(_process_source(engine, spec, paths.get(spec.table) or spec.default_path(), batch_id, check_only, error_log))
        status = _overall_status(sources)
    finally:
        log_path = error_log.close()
        ended = _utcnow()
        duration = time.perf_counter() - start
        if not check_only:
            _finalize_batch(engine, batch_id, status, ended, duration, sources)
    return IngestionResult(batch_id, status, check_only, started, ended, duration, sources, log_path)


def format_result(result: IngestionResult) -> str:
    mode = "SIMULATION (aucune écriture)" if result.check_only else f"lot {result.batch_id}"
    lines = [f"Ingestion Bronze - {mode} - statut {result.status} - {result.duration_s:.1f} s"]
    for s in result.sources:
        lines.append(
            f"  {s.table:18} {s.status:9} lues={s.rows_read:>7} insérées={s.rows_inserted:>7} "
            f"erreurs={s.rows_failed:>4} ({s.duration_s:.1f} s)" + (f"  !! {s.error}" if s.error else "")
        )
        lines += [f"      avertissement : {w}" for w in s.warnings]
    if result.error_log:
        lines.append(f"  journal d'erreurs : {result.error_log}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingestion Bronze")
    parser.add_argument("--check", action="store_true", help="lit et valide les sources sans rien écrire")
    args = parser.parse_args(argv)
    result = run_ingestion(check_only=args.check)
    print(format_result(result))
    return 0 if result.status == "SUCCEEDED" else 1


if __name__ == "__main__":
    sys.exit(main())
