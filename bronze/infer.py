"""Règles de typage explicables, empreinte SHA-256 et complétude.

Les types sont des hypothèses documentées : ils ne convertissent jamais la valeur source conservée.
Chaque colonne reçoit UNE paire (type orthogonal, type sémantique), répétée sur toutes ses lignes.
Version des règles : voir `bronze.contract.INFER_VERSION`.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

ORTHOGONAL_TYPES = ("int", "float", "bool", "text")
SEMANTIC_TYPES = ("IDENTIFIER", "NUMBER", "DATETIME", "CATEGORIAL", "FREE_TEXT", "UNKNOWN")

INT_RE = re.compile(r"[+-]?\d+")
FLOAT_RE = re.compile(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?")
DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
TIME_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)(?::([0-5]\d)(?:\.\d{1,6})?)?")
DATETIME_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})[ T]((?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d{1,6})?)?)(?:\s?(?:Z|[+-]\d{2}(?::?\d{2})?))?"
)
BOOL_VALUES = frozenset({"true", "false", "t", "f"})
IDENTIFIER_NAME_RE = re.compile(r"(?:^|_)(?:id|code|badge|name)$")
FREE_TEXT_NAME_RE = re.compile(r"(?:^|_)(?:comment|description|note|remark|commentaire)s?$")

MAX_CATEGORIES = 20  # au-delà, une colonne texte n'est plus considérée comme catégorielle
MAX_INT_CATEGORIES = 10  # entiers à très peu de valeurs (ex. gravité 1..4)
MIN_ROWS_INT_CATEGORIES = 30
DISTINCT_CAP = 50
MAX_COUNTEREXAMPLES = 5


def _is_date(value: str) -> bool:
    match = DATE_RE.fullmatch(value)
    if not match:
        return False
    try:
        dt.date(*map(int, match.groups()))
    except ValueError:
        return False
    return True


def _is_time(value: str) -> bool:
    return TIME_RE.fullmatch(value) is not None


def _is_datetime(value: str) -> bool:
    match = DATETIME_RE.fullmatch(value)
    return bool(match) and _is_date(match.group(1))


def _is_bool(value: str) -> bool:
    return value.lower() in BOOL_VALUES


def _is_binary(value: str) -> bool:
    return value in ("0", "1")


def _is_int(value: str) -> bool:
    return INT_RE.fullmatch(value) is not None


def _is_float(value: str) -> bool:
    return FLOAT_RE.fullmatch(value) is not None


def _has_leading_zero(value: str) -> bool:
    digits = value.lstrip("+-")
    return len(digits) > 1 and digits[0] == "0" and digits[1].isdigit()


_TESTS = {
    "int": _is_int,
    "float": _is_float,
    "bool": _is_bool,
    "binary01": _is_binary,
    "date": _is_date,
    "time": _is_time,
    "datetime": _is_datetime,
}


@dataclass
class ColumnProfile:
    """Accumulateur en flux : contrôle TOUTES les valeurs non vides, sans garder la colonne en mémoire."""

    name: str
    n_total: int = 0
    n_empty: int = 0
    n_leading_zero: int = 0
    n_with_space: int = 0
    max_len: int = 0
    distinct_overflow: bool = False
    matches: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_TESTS, 0))
    counterexamples: dict[str, list[str]] = field(default_factory=lambda: {k: [] for k in _TESTS})
    distinct: set[str] = field(default_factory=set)
    examples: list[str] = field(default_factory=list)

    @property
    def n_non_empty(self) -> int:
        return self.n_total - self.n_empty

    def add(self, value: str | None) -> None:
        self.n_total += 1
        if value is None or value == "":
            self.n_empty += 1
            return
        self.max_len = max(self.max_len, len(value))
        self.n_with_space += " " in value
        self.n_leading_zero += _has_leading_zero(value)
        for label, test in _TESTS.items():
            if test(value):
                self.matches[label] += 1
            elif len(self.counterexamples[label]) < MAX_COUNTEREXAMPLES:
                self.counterexamples[label].append(value)
        if not self.distinct_overflow:
            self.distinct.add(value)
            self.distinct_overflow = len(self.distinct) > DISTINCT_CAP
        if len(self.examples) < 3 and value not in self.examples:
            self.examples.append(value)


@dataclass(frozen=True)
class ColumnInference:
    name: str
    orthogonal: str
    semantic: str
    rule: str
    explanation: str
    sample_size: int  # valeurs non vides contrôlées (ici : toutes)
    n_empty: int
    hypothesis: str  # famille testée avant tout repli
    compatible_ratio: float  # part des valeurs non vides compatibles avec l'hypothèse
    examples: tuple[str, ...]
    counterexamples: tuple[str, ...]
    needs_review: bool

    def as_dict(self) -> dict:
        return {
            "column": self.name,
            "orthogonal": self.orthogonal,
            "semantic": self.semantic,
            "rule": self.rule,
            "explanation": self.explanation,
            "sample_size": self.sample_size,
            "n_empty": self.n_empty,
            "hypothesis": self.hypothesis,
            "compatible_ratio": round(self.compatible_ratio, 6),
            "examples": list(self.examples),
            "counterexamples": list(self.counterexamples),
            "needs_review": self.needs_review,
        }


def _decide(p: ColumnProfile) -> tuple[str, str, str, str, str, float, list[str], bool]:
    """Retourne (orthogonal, sémantique, règle, explication, hypothèse, compatibilité, contre-exemples, revue)."""
    n = p.n_non_empty
    ratio = lambda label: p.matches[label] / n  # noqa: E731

    if n == 0:
        return "text", "UNKNOWN", "R0", "colonne sans aucune valeur non vide", "text", 1.0, [], True
    if IDENTIFIER_NAME_RE.search(p.name):
        return "text", "IDENTIFIER", "R1", "nom en _id / _code / _badge / _name : identifiant, conservé en texte", "text", 1.0, [], False
    if FREE_TEXT_NAME_RE.search(p.name):
        return "text", "FREE_TEXT", "R2", "nom évoquant un commentaire ou une description", "text", 1.0, [], False
    if p.matches["bool"] == n:
        return "bool", "CATEGORIAL", "R3", "toutes les valeurs sont true/false", "bool", 1.0, [], False
    if p.matches["binary01"] == n:
        return "bool", "CATEGORIAL", "R4", "indicateur binaire : uniquement 0 et 1", "bool", 1.0, [], False
    for kind in ("datetime", "date", "time"):
        if p.matches[kind] == n:
            return "text", "DATETIME", "R5", f"toutes les valeurs ont le format {kind} (calendrier valide) ; reste du texte", kind, 1.0, [], False
    if p.matches["int"] == n and not p.n_leading_zero:
        categorical = not p.distinct_overflow and len(p.distinct) <= MAX_INT_CATEGORIES and n >= MIN_ROWS_INT_CATEGORIES
        if categorical:
            return "int", "CATEGORIAL", "R6a", f"entiers à {len(p.distinct)} valeurs distinctes : code ordinal probable", "int", 1.0, [], False
        return "int", "NUMBER", "R6b", "toutes les valeurs sont des entiers", "int", 1.0, [], False
    if p.matches["float"] == n and not p.n_leading_zero:
        return "float", "NUMBER", "R7", "toutes les valeurs sont des nombres décimaux", "float", 1.0, [], False

    # Colonne mixte : on ne laisse pas la majorité masquer les contradictions.
    best, best_ratio = max(
        (("float", ratio("float")), ("datetime", ratio("datetime")), ("date", ratio("date")), ("time", ratio("time"))),
        key=lambda item: item[1],
    )
    if p.matches["float"] == n and p.n_leading_zero:
        return "text", "UNKNOWN", "R8", "valeurs numériques avec zéros en tête : conversion risquée", "float", 1.0, [], True
    if best_ratio >= 0.5:
        return "text", "UNKNOWN", "R8", f"colonne mixte : {best_ratio:.1%} compatibles {best}", best, best_ratio, p.counterexamples[best], True
    if not p.distinct_overflow and len(p.distinct) <= MAX_CATEGORIES:
        return "text", "CATEGORIAL", "R9", f"{len(p.distinct)} valeurs distinctes ; à confirmer par le sens métier", "text", 1.0, [], False
    if p.n_with_space / n >= 0.5 or p.max_len >= 40:
        return "text", "FREE_TEXT", "R10", "valeurs longues ou contenant des espaces", "text", 1.0, [], False
    return "text", "UNKNOWN", "R11", "aucune règle ne s'applique", "text", 1.0, [], True


def infer_column(profile: ColumnProfile) -> ColumnInference:
    orthogonal, semantic, rule, explanation, hypothesis, ratio, counter, review = _decide(profile)
    return ColumnInference(
        name=profile.name,
        orthogonal=orthogonal,
        semantic=semantic,
        rule=rule,
        explanation=explanation,
        sample_size=profile.n_non_empty,
        n_empty=profile.n_empty,
        hypothesis=hypothesis,
        compatible_ratio=ratio,
        examples=tuple(profile.examples),
        counterexamples=tuple(counter),
        needs_review=review,
    )


def infer_values(name: str, values: list[str | None]) -> ColumnInference:
    """Raccourci pour inférer sur une liste de valeurs (tests, exemples)."""
    profile = ColumnProfile(name)
    for value in values:
        profile.add(value)
    return infer_column(profile)


def checksum_row(values: list[str | None]) -> str:
    """SHA-256 du tableau JSON ordonné des seules valeurs source (`json-values-v1`)."""
    payload = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def completeness(values: list[str | None]) -> Decimal:
    """Champs source non vides / champs source ; seuls `None` et `""` comptent comme absents."""
    if not values:
        raise ValueError("une ligne doit comporter au moins un champ source")
    present = sum(1 for value in values if value is not None and value != "")
    return (Decimal(present) / Decimal(len(values))).quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP)
