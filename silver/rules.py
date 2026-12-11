"""Conversions Bronze (texte) -> Silver (typé) : fonctions PURES, sans accès base ni état global.

Chaque fonction renvoie un `Conv` : la valeur (ou None) ET le résultat de la conversion. On ne remplace
jamais un échec par 0, on n'arrondit jamais en silence, on ne devine aucun code d'absence ('NA', '0'...).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

# Résultats d'une conversion.
OK = "OK"
EMPTY = "VIDE"  # chaîne vide dans le CSV
SQL_NULL = "NULL_SQL"  # NULL côté Bronze (SQL)
FAILED = "ECHEC"


@dataclass(frozen=True, slots=True)
class Conv:
    value: Any
    outcome: str
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome == OK


_DECIMAL_RE = re.compile(r"[+-]?\d+(\.\d+)?")
_INT_RE = re.compile(r"[+-]?\d+")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME_RE = re.compile(r"(\d{2}):(\d{2})(?::(\d{2}))?")
_NAIVE_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")
_AWARE_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})([+-]\d{2})(?::?(\d{2}))?")


def _absent(raw: str | None) -> Conv | None:
    if raw is None:
        return Conv(None, SQL_NULL)
    if raw.strip() == "":
        return Conv(None, EMPTY)
    return None


def fail(raw: str, reason: str) -> Conv:
    return Conv(None, FAILED, f"{reason} : {raw!r}")


def to_decimal(raw: str | None, scale: int = 3, precision: int = 10) -> Conv:
    """'46.348' -> Decimal('46.348'). Texte non numérique ou trop de décimales => échec (pas d'arrondi)."""
    absent = _absent(raw)
    if absent:
        return absent
    text = raw.strip()  # type: ignore[union-attr]
    if not _DECIMAL_RE.fullmatch(text):
        return fail(text, "non numérique")
    value = Decimal(text)
    if -value.as_tuple().exponent > scale:  # type: ignore[operator]
        return fail(text, f"plus de {scale} décimales (arrondi refusé)")
    if len(value.as_tuple().digits) - (-value.as_tuple().exponent) > precision - scale:  # type: ignore[operator]
        return fail(text, "hors capacité NUMERIC")
    return Conv(value, OK)


def to_int(raw: str | None, lo: int | None = None, hi: int | None = None) -> Conv:
    absent = _absent(raw)
    if absent:
        return absent
    text = raw.strip()  # type: ignore[union-attr]
    if not _INT_RE.fullmatch(text):
        return fail(text, "non entier")
    value = int(text)
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        return fail(text, f"hors domaine [{lo}, {hi}]")
    return Conv(value, OK)


def to_bool01(raw: str | None) -> Conv:
    absent = _absent(raw)
    if absent:
        return absent
    text = raw.strip()  # type: ignore[union-attr]
    if text == "0":
        return Conv(False, OK)
    if text == "1":
        return Conv(True, OK)
    return fail(text, "attendu '0' ou '1'")


def to_date(raw: str | None) -> Conv:
    absent = _absent(raw)
    if absent:
        return absent
    text = raw.strip()  # type: ignore[union-attr]
    if not _DATE_RE.fullmatch(text):
        return fail(text, "format AAAA-MM-JJ attendu")
    try:
        return Conv(dt.date.fromisoformat(text), OK)
    except ValueError:
        return fail(text, "date impossible")


def to_local_timestamp(raw: str | None) -> Conv:
    """'2025-06-01 00:00:00' -> datetime SANS fuseau. Conservé pour une source dont le fuseau est inconnu."""
    absent = _absent(raw)
    if absent:
        return absent
    text = raw.strip()  # type: ignore[union-attr]
    match = _NAIVE_TS_RE.fullmatch(text)
    if not match:
        return fail(text, "format AAAA-MM-JJ hh:mm:ss attendu")
    try:
        return Conv(dt.datetime.fromisoformat(f"{match[1]}T{match[2]}"), OK)
    except ValueError:
        return fail(text, "horodatage impossible")


def to_utc_timestamp(raw: str | None, assume_utc: bool = False) -> Conv:
    """'2025-06-15 10:00:00+00' -> datetime avec fuseau (décalage explicite de la source conservé).

    `assume_utc=True` : une source SANS décalage est lue en UTC. Ce n'est pas une devinette : c'est la règle
    métier Q2 (toutes les heures sont en UTC), à n'activer que pour les colonnes concernées.
    """
    absent = _absent(raw)
    if absent:
        return absent
    text = raw.strip()  # type: ignore[union-attr]
    naive = _NAIVE_TS_RE.fullmatch(text)
    if naive and assume_utc:
        try:
            return Conv(dt.datetime.fromisoformat(f"{naive[1]}T{naive[2]}").replace(tzinfo=dt.timezone.utc), OK)
        except ValueError:
            return fail(text, "horodatage impossible")
    match = _AWARE_TS_RE.fullmatch(text)
    if not match:
        return fail(text, "horodatage avec décalage explicite attendu" if not assume_utc else "format AAAA-MM-JJ hh:mm:ss attendu")
    hours, minutes = int(match[3]), int(match[4] or 0)
    sign = -1 if match[3].startswith("-") else 1
    offset = dt.timezone(dt.timedelta(hours=hours, minutes=sign * minutes))
    try:
        return Conv(dt.datetime.fromisoformat(f"{match[1]}T{match[2]}").replace(tzinfo=offset), OK)
    except ValueError:
        return fail(text, "horodatage impossible")


def combine_date_time(raw_date: str | None, raw_time: str | None, assume_utc: bool = False) -> Conv:
    """date + heure d'un incident -> un seul instant (UTC si `assume_utc`, règle métier Q2)."""
    for part in (raw_date, raw_time):
        absent = _absent(part)
        if absent:
            return absent
    date_text, time_text = raw_date.strip(), raw_time.strip()  # type: ignore[union-attr]
    time_match = _TIME_RE.fullmatch(time_text)
    if not _DATE_RE.fullmatch(date_text) or not time_match:
        return fail(f"{date_text} {time_text}", "date AAAA-MM-JJ et heure hh:mm attendues")
    try:
        instant = dt.datetime.fromisoformat(f"{date_text}T{time_match[1]}:{time_match[2]}:{time_match[3] or '00'}")
    except ValueError:
        return fail(f"{date_text} {time_text}", "instant impossible")
    return Conv(instant.replace(tzinfo=dt.timezone.utc) if assume_utc else instant, OK)


def to_identifier(raw: str | None, max_len: int = 16) -> Conv:
    """Identifiant : texte, espaces de bord retirés, jamais converti en nombre."""
    absent = _absent(raw)
    if absent:
        return absent
    text = raw.strip()  # type: ignore[union-attr]
    return Conv(text, OK) if len(text) <= max_len else fail(text, f"plus de {max_len} caractères")


def to_text(raw: str | None, max_len: int) -> Conv:
    return to_identifier(raw, max_len)


def to_category(raw: str | None, allowed: list[str] | None = None, case: str | None = None, max_len: int = 64) -> Conv:
    """Catégorie : espaces retirés, casse unifiée si demandé, valeur hors nomenclature => échec tracé."""
    base = to_identifier(raw, max_len)
    if not base.ok:
        return base
    value = base.value
    if case == "upper":
        value = value.upper()
    elif case == "lower":
        value = value.lower()
    if allowed is not None and value not in allowed:
        return fail(str(raw), f"hors nomenclature {allowed}")
    return Conv(value, OK)


def pseudonymize(value: str, salt: str) -> str:
    """HMAC-SHA256 tronqué à 16 hex : stable (même entrée => même pseudonyme), non réversible sans le sel."""
    normalized = " ".join(value.split()).casefold()
    return hmac.new(salt.encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
