"""Lecture des sources : inventaire, CSV en flux et extraction des INSERT SQL (sans jamais exécuter le SQL)."""

from __future__ import annotations

import codecs
import csv
import hashlib
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import sqlglot
from sqlglot import exp

from bronze.contract import SENSITIVE_COLUMNS, SOURCES, SourceSpec

PADDING_CHARS = " \t"


class SourceError(Exception):
    """Source inutilisable dans son ensemble (en-têtes, SQL non pris en charge...)."""


@dataclass(frozen=True)
class FileInfo:
    path: Path
    size_bytes: int
    encoding: str
    sha256: str


@dataclass(frozen=True, slots=True)
class Record:
    """Un enregistrement lu. `values is None` signifie ligne rejetée (voir `error`)."""

    index: int  # rang dans la source logique, à partir de 1, sans l'en-tête CSV
    values: list[str | None] | None
    error: str | None = None
    padded_cells: int = 0


@dataclass
class SqlTable:
    columns: list[str]
    rows: list[list[str | None]] = field(default_factory=list)


@dataclass
class SqlAnalysis:
    statements: Counter[str] = field(default_factory=Counter)
    ddl_tables: list[str] = field(default_factory=list)
    inserts: dict[str, SqlTable] = field(default_factory=dict)
    unsupported: list[str] = field(default_factory=list)
    on_conflict_ignored: int = 0


def describe_file(path: Path) -> FileInfo:
    """Taille en octets, empreinte SHA-256 et encodage (US-ASCII ou UTF-8 strict)."""
    digest = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")()
    ascii_only = True
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
            ascii_only = ascii_only and chunk.isascii()
            try:
                decoder.decode(chunk)
            except UnicodeDecodeError as exc:
                raise SourceError(f"{path.name} n'est pas de l'UTF-8 valide : {exc}") from exc
    decoder.decode(b"", final=True)
    encoding = "US-ASCII (compatible UTF-8)" if ascii_only else "UTF-8"
    return FileInfo(path, size, encoding, digest.hexdigest())


def _strip_padding(cells: list[str]) -> tuple[list[str], int]:
    stripped = [cell.strip(PADDING_CHARS) for cell in cells]
    return stripped, sum(1 for before, after in zip(cells, stripped) if before != after)


def csv_delimiter(path: Path) -> str:
    """Le délimiteur est le séparateur le plus fréquent de la ligne d'en-tête."""
    with path.open(newline="", encoding="utf-8") as handle:
        header = handle.readline()
    return max(",;\t|", key=header.count)


def read_csv_header(path: Path) -> list[str]:
    with path.open(newline="", encoding="utf-8") as handle:
        raw = next(csv.reader(handle), [])
    return _strip_padding(raw)[0]


def _check_header(spec: SourceSpec, header: list[str]) -> list[int]:
    duplicates = sorted(name for name, n in Counter(header).items() if n > 1)
    if duplicates:
        raise SourceError(f"{spec.table} : en-têtes dupliqués {duplicates}")
    missing = [name for name in spec.fields if name not in header]
    unexpected = [name for name in header if name not in spec.fields]
    if missing or unexpected:
        raise SourceError(f"{spec.table} : colonnes manquantes {missing}, inattendues {unexpected}")
    return [header.index(name) for name in spec.fields]


def _iter_csv(spec: SourceSpec, path: Path) -> Iterator[Record]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        header_raw = next(reader, None)
        if header_raw is None:
            raise SourceError(f"{path.name} est vide")
        header, _ = _strip_padding(header_raw)
        positions = _check_header(spec, header)
        for index, row in enumerate(reader, start=1):
            if len(row) != len(header):
                yield Record(index, None, error="BAD_WIDTH")
                continue
            stripped, padded = _strip_padding(row)
            yield Record(index, [stripped[p] for p in positions], padded_cells=padded)


def _literal(expression: exp.Expression) -> str | None:
    if isinstance(expression, exp.Null):
        return None
    if isinstance(expression, exp.Boolean):
        return "true" if expression.this else "false"
    if isinstance(expression, exp.Literal):
        return str(expression.this)
    raise ValueError(type(expression).__name__)


def analyse_sql(path: Path) -> SqlAnalysis:
    """Lit les `INSERT ... VALUES` littéraux. DDL, ON CONFLICT, BEGIN/COMMIT sont inventoriés, jamais exécutés."""
    analysis = SqlAnalysis()
    for statement in sqlglot.parse(path.read_text(encoding="utf-8"), read="postgres"):
        if statement is None:
            continue
        analysis.statements[type(statement).__name__] += 1
        if isinstance(statement, exp.Create):
            if str(statement.args.get("kind")).upper() == "TABLE":
                analysis.ddl_tables.append(statement.this.this.name)
            continue
        if not isinstance(statement, exp.Insert):
            continue
        if not isinstance(statement.this, exp.Schema) or not isinstance(statement.expression, exp.Values):
            analysis.unsupported.append("INSERT sans liste de colonnes ou sans VALUES (INSERT ... SELECT ?)")
            continue
        if statement.args.get("conflict"):
            analysis.on_conflict_ignored += 1
        table = statement.this.this.name
        columns = [column.name for column in statement.this.expressions]
        target = analysis.inserts.setdefault(table, SqlTable(columns))
        if target.columns != columns:
            raise SourceError(f"{table} : listes de colonnes différentes entre deux INSERT")
        for values in statement.expression.expressions:
            if not isinstance(values, exp.Tuple) or len(values.expressions) != len(columns):
                raise SourceError(f"{table} : nombre de valeurs incohérent")
            try:
                target.rows.append([_literal(expression) for expression in values.expressions])
            except ValueError as exc:
                analysis.unsupported.append(f"{table} : expression {exc} non prise en charge")
    return analysis


def _iter_sql(spec: SourceSpec, path: Path) -> Iterator[Record]:
    analysis = analyse_sql(path)
    if analysis.unsupported:
        raise SourceError("; ".join(sorted(set(analysis.unsupported))))
    table = analysis.inserts.get(spec.sql_table or "")
    if table is None:
        raise SourceError(f"aucun INSERT pour la table {spec.sql_table!r} dans {path.name}")
    _check_header(spec, table.columns)
    positions = [table.columns.index(name) for name in spec.fields]
    for index, row in enumerate(table.rows, start=1):
        yield Record(index, [row[p] for p in positions])


def iter_records(spec: SourceSpec, path: Path | None = None) -> Iterator[Record]:
    path = path or spec.default_path()
    yield from (_iter_csv(spec, path) if spec.kind == "csv" else _iter_sql(spec, path))


def mask_row(columns: list[str], values: list[str | None]) -> list[str | None]:
    return ["***" if name in SENSITIVE_COLUMNS and value else value for name, value in zip(columns, values)]


def inventory(paths: dict[str, Path] | None = None) -> list[dict]:
    """Une ligne par structure : fichier, taille, encodage, colonnes, nombre d'enregistrements."""
    paths = paths or {}
    rows: list[dict] = []
    infos: dict[Path, FileInfo] = {}
    for spec in SOURCES.values():
        path = paths.get(spec.table) or spec.default_path()
        info = infos.setdefault(path, describe_file(path))
        count = rejected = 0
        first_rows: list[list[str | None]] = []
        for record in iter_records(spec, path):
            count += 1
            if record.values is None:
                rejected += 1
            elif len(first_rows) < 3:
                first_rows.append(mask_row(list(spec.fields), record.values))
        rows.append(
            {
                "table": f"bronze.{spec.table}",
                "fichier": path.name,
                "taille_octets": info.size_bytes,
                "encodage": info.encoding,
                "structure": f"CSV, délimiteur {csv_delimiter(path)!r}" if spec.kind == "csv" else f"INSERT INTO {spec.sql_table}",
                "colonnes": list(spec.fields),
                "enregistrements": count,
                "attendus": spec.expected_rows,
                "lignes_rejetees": rejected,
                "premieres_lignes": first_rows,
            }
        )
    return rows
