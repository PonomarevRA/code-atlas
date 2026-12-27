"""Workbook-local dependency links for a completed sparse OOXML document tree."""

from collections import Counter

from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.formula.translate import Translator, TranslatorError

from .xlsx_references import MAX_FORMULA_CHARS, address_bounds, formula_references

# Bound derived evidence independently of the number of physical cells. Count
# candidate visits as well as unique edges so repeated ranges cannot evade limits.
MAX_DEPENDENCIES = 50_000
MAX_REFERENCES = 10_000
MAX_VISITS = 200_000


def _shared_key(cell):
    """
    Return the sheet-scoped shared index of cell, or None for other formulas.

    An empty index cannot identify a master, even if there is only one on a sheet.
    """
    attributes = cell["attributes"]
    source = attributes["formulaAttributes"]
    if source.get("t") == "shared" and source.get("si"):
        return attributes["sheetName"], source["si"]
    return None


def _translate(master, cell):
    """
    Derive the shared expression at cell only inside the declared master range.

    Return a leading-equals formula, or None for invalid or missing evidence.
    Translation only shifts relative coordinates and never computes values.
    """
    if master is None:
        return None
    attributes = master["attributes"]
    bounds = address_bounds(attributes["formulaAttributes"].get("ref", ""))
    if not bounds or None in bounds or len(attributes["formula"]) > MAX_FORMULA_CHARS + 1:
        return None
    left, top, right, bottom = bounds
    for member in (master, cell):
        row = member["attributes"]["row"] + 1
        column = member["attributes"]["column"] + 1
        if not (top <= row <= bottom and left <= column <= right):
            return None
    try:
        translator = Translator(attributes["formula"], origin=master["label"])
        return translator.translate_formula(cell["label"])
    except (TranslatorError, TokenizerError, IndexError, ValueError, RecursionError):
        return None


class FormulaGraph:
    """Resolve forward references once all sheets and physical cells are known."""

    def __init__(self, builder):
        """
        Index a complete TreeBuilder by sheet and canonical physical address.

        The builder remains local to one workbook. Duplicate shared masters are
        ambiguous and cannot supply text for a follower.
        """
        self.builder = builder
        self.sheets = {}
        self.folded_sheets = {}
        self.targets = {}
        self.formulas = []
        self.masters = {}
        self.visits = 0
        self.stats = dict(formulas=0, dependencies=0, missingCells=0, ranges=0,
                          partialFormulas=0, sharedTranslated=0)
        for node in builder.nodes:
            if node["kind"] == "sheet":
                name = node["label"]
                if name in self.sheets:
                    raise ValueError("xlsx_duplicate_sheet")
                self.sheets[name] = node
                folded = name.casefold()
                self.folded_sheets[folded] = None if folded in self.folded_sheets else node
            elif node["kind"] == "cell":
                attributes = node["attributes"]
                self.targets[attributes["sheetName"], node["label"]] = node["id"]
                if "formula" in attributes:
                    self.formulas.append(node)
                    key = _shared_key(node)
                    if key and attributes["formula"]:
                        self.masters[key] = None if key in self.masters else node

    def _formula(self, cell, issues):
        """
        Read the expression of cell and charge any derived text to the tree.

        Return None and record the reason in issues if the expression cannot be
        reconstructed. Keep original formula attributes and saved cache intact.
        """
        attributes = cell["attributes"]
        if attributes["formula"] is not None:
            return attributes["formula"]
        formula = _translate(self.masters.get(_shared_key(cell)), cell)
        if not formula:
            issues.add("xlsx_unresolved_formula")
            return None
        size = len(formula.encode("utf-8"))
        if self.builder.text_bytes + size > self.builder.max_text_bytes:
            issues.add("xlsx_formula_text_limit")
            return None
        self.builder.text_bytes += size
        cell["text"] = formula
        attributes.update(formula=formula, formulaStatus="translated_shared")
        self.stats["sharedTranslated"] += 1
        return formula

    def _target(self, sheet, address):
        """
        Resolve a canonical address on sheet, reusing the physical cell first.

        For a missing cell or compact range add one reference under the sheet.
        Return its local ID or None when derived evidence would exceed a budget.
        """
        name = sheet["label"]
        key = name, address
        if key in self.targets:
            return self.targets[key]
        builder = self.builder
        if self.stats["missingCells"] + self.stats["ranges"] >= MAX_REFERENCES:
            return None
        if len(builder.nodes) >= builder.max_nodes or builder.text_bytes + len(address) > builder.max_text_bytes:
            return None
        locator = {**sheet["sourceLocator"], "range": address}
        if ":" in address:
            attributes = {"sheetName": name, "referenceKind": "range"}
            self.stats["ranges"] += 1
        else:
            attributes = {"sheetName": name, "referenceKind": "cell", "present": False}
            self.stats["missingCells"] += 1
        target = builder.add("reference", sheet["id"], address, source_locator=locator, attributes=attributes)
        self.targets[key] = target
        return target

    def _link(self, cell, formula, issues):
        """
        Add one directed edge per distinct target of formula on the source cell.

        Preserve the first literal operand. Add omissions to issues instead of
        fabricating a target on the current sheet or failing the whole import.
        """
        attributes = cell["attributes"]
        seen = set()
        for name, address, operand in formula_references(formula, attributes["sheetName"], issues):
            if self.visits >= MAX_VISITS or len(self.builder.edges) >= MAX_DEPENDENCIES:
                issues.add("xlsx_dependency_limit")
                break
            self.visits += 1
            sheet = self.sheets.get(name)
            if sheet is None:
                folded = name.casefold()
                if folded not in self.folded_sheets:
                    issues.add("xlsx_unknown_sheet")
                    continue
                sheet = self.folded_sheets[folded]
                if sheet is None:
                    issues.add("xlsx_ambiguous_sheet")
                    continue
            target = self._target(sheet, address)
            if target is None:
                issues.add("xlsx_reference_limit")
                continue
            if target in seen:
                continue
            seen.add(target)
            self.builder.edges.append({
                "source": cell["id"], "target": target, "kind": "formula_reference",
                "reference": operand, "relation": "references", "certainty": "literal",
            })

    def build(self):
        """
        Append workbook-local links and return partial-coverage statistics.

        Each formula records its own issue codes. Workbook warnings aggregate
        these codes so unresolved expressions do not flood the manifest.
        """
        counts = Counter()
        for cell in self.formulas:
            issues = set()
            formula = self._formula(cell, issues)
            if formula:
                self._link(cell, formula, issues)
            cell["attributes"]["formulaIssues"] = sorted(issues)
            if issues:
                self.stats["partialFormulas"] += 1
                counts.update(issues)
        self.stats["formulas"] = len(self.formulas)
        self.stats["dependencies"] = len(self.builder.edges)
        for issue in sorted(counts):
            self.builder.warnings.append(f"{issue}: {counts[issue]} formula(s)")
        return {"formulaStats": self.stats, "reasonCodes": ["xlsx_noncell_objects_not_extracted", *sorted(counts)]}
