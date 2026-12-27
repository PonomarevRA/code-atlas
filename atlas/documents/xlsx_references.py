"""Static A1 operands from Excel formulas, with bounded range expansion."""

import re

from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.utils.cell import get_column_letter, range_boundaries

MAX_FORMULA_CHARS = 8192
MAX_RANGE_CELLS = 128
MAX_ROWS = 1048576
MAX_COLUMNS = 16384
_COLUMN = r"\$?[A-Za-z]{1,3}"
_ROW = r"\$?[1-9][0-9]{0,6}"
_CELL = _COLUMN + _ROW
_ADDRESS = re.compile(rf"{_CELL}(?::{_CELL})?|{_COLUMN}:{_COLUMN}|{_ROW}:{_ROW}")


def address_bounds(address):
    """
    Validate an A1 address against Excel grid limits before enumerating it.

    Return inclusive column/row bounds for address, including reversed ranges.
    Whole axes retain None for the other dimension. Names and malformed or
    out-of-grid operands return None, even if a prefix looks like a cell.
    """
    if not _ADDRESS.fullmatch(address):
        return None
    left, top, right, bottom = range_boundaries(address)
    if left is not None:
        left, right = sorted((left, right))
        if right > MAX_COLUMNS:
            return None
    if top is not None:
        top, bottom = sorted((top, bottom))
        if bottom > MAX_ROWS:
            return None
    return left, top, right, bottom


def _addresses(bounds):
    """
    Yield canonical A1 labels for inclusive bounds returned by address_bounds.

    Keep whole axes and rectangles larger than MAX_RANGE_CELLS as one target.
    """
    left, top, right, bottom = bounds
    if left is None:
        yield f"{top}:{bottom}"
    elif top is None:
        yield f"{get_column_letter(left)}:{get_column_letter(right)}"
    elif (right - left + 1) * (bottom - top + 1) > MAX_RANGE_CELLS:
        yield f"{get_column_letter(left)}{top}:{get_column_letter(right)}{bottom}"
    else:
        for row in range(top, bottom + 1):
            for column in range(left, right + 1):
                yield f"{get_column_letter(column)}{row}"


def _operand(reference, current_sheet, issues):
    """
    Resolve one RANGE token against current_sheet without evaluating any name.

    Yield sheet, canonical A1 target and original reference. Append partial
    coverage codes to issues for unsupported operands and unexpanded ranges.
    """
    sheet, separator, address = reference.rpartition("!")
    if "[" in sheet or "]" in sheet:
        issues.add("xlsx_external_reference")
        return
    if "[" in address or "]" in address:
        issues.add("xlsx_structured_reference")
        return
    if ":" in sheet:
        # Both endpoints may explicitly name the same sheet. Other qualifiers
        # spanning sheets cannot be represented as one local rectangle.
        first, _, last = sheet.rpartition(":")
        first_sheet, bang, first_cell = first.rpartition("!")
        if not bang or first_sheet != last:
            issues.add("xlsx_3d_reference")
            return
        sheet, address = last, first_cell + ":" + address
    if not separator:
        sheet = current_sheet
    elif sheet.startswith("'") and sheet.endswith("'"):
        sheet = sheet[1:-1].replace("''", "'")

    bounds = address_bounds(address)
    if bounds is None:
        issues.add("xlsx_named_or_unsupported_reference")
        return
    for target in _addresses(bounds):
        if ":" in target:
            issues.add("xlsx_range_not_expanded")
        yield sheet, target, reference


def _operands(tokens):
    """
    Yield (type, subtype, value) from tokens, joining spaced range endpoints.

    Excel accepts "Other!A1 : B2". The tokenizer can split that address into
    three operands, which would incorrectly resolve B2 on the current sheet.
    Only join across a colon and leave quoted text intact.
    """
    items = [token for token in tokens if token.type != "WHITE-SPACE"]
    index = 0
    while index < len(items):
        token = items[index]
        index += 1
        parts = [token.value]
        if token.subtype in {"RANGE", "NUMBER"}:
            while index < len(items) and items[index].subtype in {"RANGE", "NUMBER"}:
                value = items[index].value
                if not (parts[-1].endswith(":") or value.startswith(":")):
                    break
                parts.append(value)
                index += 1
        subtype = "RANGE" if len(parts) > 1 else token.subtype
        value = "".join(parts)
        # The tokenizer can attach the colon to the operand before a function,
        # or to the operand after it. Keep the literal endpoint in both cases.
        if subtype == "RANGE" and index < len(items) and items[index].type == "FUNC" and items[index].subtype == "OPEN":
            value = value.removesuffix(":")
        yield token.type, subtype, value


def formula_references(formula, current_sheet, issues):
    """
    Yield static (sheet, address, operand) tuples from a leading-equals formula.

    Unqualified operands use current_sheet. Record diagnostics in issues, keeping
    quoted text inert and literal inputs of dynamic functions visible. A malformed
    or oversized formula stays in the document even when no links can be read.
    """
    if len(formula) > MAX_FORMULA_CHARS + 1:
        issues.add("xlsx_formula_length_limit")
        return
    try:
        tokens = Tokenizer(formula).items
    except (TokenizerError, IndexError, ValueError):
        issues.add("xlsx_formula_syntax")
        return

    previous_error = False
    after_function = False
    for kind, subtype, value in _operands(tokens):
        error = subtype == "ERROR" or (subtype == "RANGE" and "#REF!" in value)
        if kind == "FUNC" and subtype == "OPEN":
            # openpyxl emits A1:INDIRECT( as one function token.
            prefix, colon, function = value[:-1].rpartition(":")
            if colon and prefix and not previous_error:
                yield from _operand(prefix, current_sheet, issues)
            name = function.rsplit(".", 1)[-1].upper()
            if name in {"INDIRECT", "OFFSET"}:
                issues.add("xlsx_dynamic_reference")
        elif error:
            issues.add("xlsx_formula_error")
        elif subtype == "RANGE" and not previous_error:
            if after_function:
                value = value.removeprefix(":")
            yield from _operand(value, current_sheet, issues)
        # Excel can serialize deleted sheet references as #REF!A1. The tokenizer
        # emits a second RANGE token for A1 even though it has no local meaning.
        previous_error = error
        after_function = kind == "FUNC" and subtype == "CLOSE"
