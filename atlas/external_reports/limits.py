"""Budgets and strict JSON primitives shared by the offline importers."""

import json
import math

MAX_REPORT_BYTES = 32 * 1024 * 1024
MAX_RECORDS = 100_000


class ReportError(ValueError):
    """An unsupported, malformed or over-budget report. Messages omit input values."""


def _object(pairs: list) -> dict:
    """
    Reject duplicate names in object pairs before JSON decoding can hide a conflict.
    """
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ReportError("Duplicate JSON field")
    return result


def _float(value: str) -> float:
    """
    Reject non-finite JSON numbers including overflowing exponent notation.
    """
    number = float(value)
    if not math.isfinite(number):
        raise ReportError("Invalid JSON number")
    return number


def parse_json(data: bytes) -> dict:
    """
    Decode an untrusted UTF-8 JSON object within the import budget.

    Args:
        data: Raw bytes, optionally with a UTF-8 BOM.
    Returns:
        The decoded root object. No external references are opened.
    Raises:
        ReportError: Invalid JSON, oversized input or excessive structural density.
    """
    if not isinstance(data, bytes) or len(data) > MAX_REPORT_BYTES:
        raise ReportError("Expected at most 32 MiB of JSON bytes")
    # Even tiny empty arrays can exhaust memory before json.loads returns.
    # Counting punctuation inside strings too keeps this check cheap and conservative.
    if data.count(b'[') + data.count(b'{') > 850_000 or data.count(b',') > 2_000_000:
        raise ReportError("JSON structure exceeds import budget")
    try:
        decoded = json.loads(data.decode('utf-8-sig'), object_pairs_hook=_object,
                             parse_float=_float, parse_constant=_float)
    except (ValueError, RecursionError) as exc:
        raise ReportError("Invalid or excessively nested UTF-8 JSON") from exc
    return mapping(decoded)


def mapping(value: object) -> dict:
    """
    Require a JSON object and reject malformed fields with ReportError.
    """
    if not isinstance(value, dict):
        raise ReportError("Expected a JSON object")
    return value


def records(parent: dict, key: str, *, required: bool = False) -> list[dict]:
    """
    Return the ordered object array at parent[key], empty when optional and missing.

    Raises:
        ReportError: A required field is missing or the array exceeds the record limit.
    """
    values = parent.get(key, None if required else [])
    if not isinstance(values, list) or len(values) > MAX_RECORDS:
        raise ReportError("Expected an array of at most 100000 records")
    if not all(isinstance(value, dict) for value in values):
        raise ReportError("Expected object records")
    return values


def text(value: object, limit: int = 4096) -> str:
    """
    Accept a bounded UTF-8 string or absent optional value, otherwise raise ReportError.

    The limit is in Unicode code points. Unpaired surrogates cannot be persisted.
    """
    if value is None:
        return ''
    if not isinstance(value, str) or len(value) > limit:
        raise ReportError("Invalid text field or length")
    try:
        value.encode('utf-8')
    except UnicodeError as exc:
        raise ReportError("Invalid Unicode text") from exc
    return value


def identifier(value: object) -> str:
    """
    Require a nonblank text identifier without control characters.
    """
    value = text(value, 1024)
    if not value.strip() or not value.isprintable():
        raise ReportError("Expected a nonempty identifier")
    return value


def coordinate(value: object, default: int = 0) -> int:
    """
    Read a one-based SARIF coordinate, using default only for missing values.
    """
    if value is None:
        return default
    if type(value) is not int or not 1 <= value <= 2_147_483_647:
        raise ReportError("Invalid source coordinate")
    return value
