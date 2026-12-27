"""Project one captured workbook into Atlas nodes without publishing cell values."""

from hashlib import sha256
from pathlib import PurePosixPath
import re


def _identity(file, kind, sheet='', address=''):
    """Keep cell IDs stable across edits, including a change from literal to formula."""
    # Excel can contain two distinct sheet names that fold to the same Unicode string.
    key = '\0'.join((file, kind, sheet, address.upper()))
    return 'xlsx:' + sha256(key.encode('utf-8')).hexdigest()[:32]


def _address(sheet, address):
    """Escape embedded apostrophes in sheet names using Excel's A1 notation."""
    if not re.fullmatch(r'[\w.]+', sheet):
        sheet = "'" + sheet.replace("'", "''") + "'"
    return f'{sheet}!{address}'


def _node(file, kind, label, sheet='', address=''):
    """Create a declaration with a workbook locator, never a fabricated source line."""
    locator = {'sheet': sheet, 'address': address}
    return {'id': _identity(file, kind, sheet, address), 'label': label, 'name': label,
            'kind': kind, 'file': file, 'line': None, 'file_type': 'xlsx',
            'provider': 'document-xlsx', 'community': None, 'excel': locator}


def _link(source, target, relation):
    """Keep ownership separate from the edges used for dependency walks."""
    return {'source': source, 'target': target, 'relation': relation, 'confidence': 'EXTRACTED'}


def _cell(file, row, sheet):
    """Select only structural evidence and formula text from a sparse document cell."""
    attributes = row['attributes']
    address = row['sourceLocator']['range'].upper()
    kind = 'excel_range' if attributes.get('referenceKind') == 'range' else 'excel_cell'
    node = _node(file, kind, _address(sheet, address), sheet, address)
    locator = node['excel']
    if 'formulaStatus' in attributes:
        formula = attributes.get('formula')
        if formula and len(formula) > 8193:
            raise ValueError('xlsx_formula_limit')
        locator.update(formula=formula, formulaStatus=attributes['formulaStatus'],
                       issues=attributes.get('formulaIssues', []))
    if attributes.get('present') is False:
        locator['present'] = False
    return node


def project_workbook(file, tree):
    """Translate local references in two passes so forward and cross-sheet links work.

    Return nodes and edges for one workbook only. Reject ambiguous coordinates
    before any of them can be appended to the project's published graph.
    """
    book = _node(file, 'file', PurePosixPath(file).name)
    nodes, edges = [book], []
    sheets, cells = {}, {}
    targets = {edge['target'] for edge in tree['edges'] if edge.get('kind') == 'formula_reference'}
    for row in tree['nodes']:
        if row['kind'] != 'sheet':
            continue
        name = row['label']
        sheet_id = row['sourceLocator']['sheetId']
        if not name or len(name) > 255 or not sheet_id or sheet_id in sheets:
            raise ValueError('xlsx_invalid_sheet')
        sheet = _node(file, 'excel_sheet', name, name)
        sheets[sheet_id] = sheet
        nodes.append(sheet)
        edges.append(_link(book['id'], sheet['id'], 'contains'))
    if not sheets:
        raise ValueError('xlsx_no_sheets')
    for row in tree['nodes']:
        attrs = row['attributes']
        if row['kind'] != 'cell' and attrs.get('referenceKind') not in {'cell', 'range'}:
            continue
        if attrs.get('valueStatus') == 'empty' and row['id'] not in targets:
            continue
        sheet = sheets[row['sourceLocator']['sheetId']]
        node = _cell(file, row, sheet['label'])
        nodes.append(node)
        cells[row['id']] = node['id']
        edges.append(_link(sheet['id'], node['id'], 'contains'))
    if len({node['id'] for node in nodes}) != len(nodes):
        raise ValueError('xlsx_duplicate_coordinate')
    for edge in tree['edges']:
        if edge.get('kind') == 'formula_reference':
            edges.append(_link(cells[edge['source']], cells[edge['target']], 'formula_reference'))
    return nodes, edges
