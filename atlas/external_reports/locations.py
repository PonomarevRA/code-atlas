"""Resolve SARIF artifact references and preserve positions, related sites and ordered flows."""

from hashlib import sha256
import re

from .limits import ReportError, coordinate, mapping, records, text
from .paths import SourcePaths


def message_text(parent: dict) -> str:
    """
    Return the analyzer's plain message or uninterpreted markdown from parent.

    Never render analyzer markup, execute substitutions or include source snippets.
    """
    message = mapping(parent.get('message', {}))
    return text(message.get('text') or message.get('markdown') or message.get('id'), 65536)


def table_entry(table: list, index: object) -> dict:
    """
    Resolve a zero-based SARIF table index, allowing -1 or None for inline records.
    """
    if index is None:
        return {}
    if type(index) is not int or index < -1 or index >= len(table):
        raise ReportError("Invalid SARIF table index")
    return {} if index == -1 else table[index]


def _optional_index(value: object) -> int:
    """
    Preserve SARIF location IDs and execution order, with -1 for absent values.
    """
    if value is None:
        return -1
    if type(value) is not int or not -1 <= value <= 2_147_483_647:
        raise ReportError("Invalid location ID or execution order")
    return value


class Locations:
    """A run-local artifact table and the column convention of the producing tool."""

    def __init__(self, run: dict, source_root: str):
        """
        Index the run's optional artifact hashes by path under source_root.

        Raises:
            ReportError: Unsupported coordinate units or conflicting file digests.
        """
        self.paths = SourcePaths(source_root, run.get('originalUriBaseIds', {}))
        self.symbols = records(run, 'logicalLocations')
        self.column_kind = text(run.get('columnKind', 'utf16CodeUnits'))
        if self.column_kind not in ('utf16CodeUnits', 'unicodeCodePoints'):
            raise ReportError("Unsupported SARIF column kind")
        # A short reference can expand to a long URI thousands of times.
        # Charge before materializing an entire run or a single large code flow.
        self.remaining_path_bytes = 32 * 1024 * 1024
        self.artifacts = []
        self.hashes = {}
        for item in records(run, 'artifacts'):
            file = self.paths.resolve(mapping(item.get('location', {})))
            self._charge_path(file)
            hashes = mapping(item.get('hashes', {}))
            digest = text(hashes.get('sha-256') or hashes.get('sha256')).lower()
            if digest and not re.fullmatch('[a-f0-9]{64}', digest):
                raise ReportError("Invalid artifact SHA-256")
            if file and digest and self.hashes.setdefault(file, digest) != digest:
                raise ReportError("Conflicting SARIF artifact hashes")
            self.artifacts.append({'file': file, 'sha256': digest})

    def _charge_path(self, file: str) -> None:
        """
        Bound the aggregate size of resolved paths, including repeated table entries.
        """
        self.remaining_path_bytes -= len(file.encode('utf-8'))
        if self.remaining_path_bytes < 0:
            raise ReportError("Expanded SARIF paths exceed 32 MiB")

    def _identity(self, location: dict, physical: dict) -> dict:
        """
        Use a unique qualified logical name and an optional digest of source context.

        Normalize line endings before hashing. Neither the source snippet nor a
        guessed simple name becomes an exported identity.
        """
        logical = records(location, 'logicalLocations')
        identity = {}
        if len(logical) == 1:
            symbol = logical[0]
            indexed = table_entry(self.symbols, symbol.get('index'))
            name = text(symbol.get('fullyQualifiedName') or indexed.get('fullyQualifiedName'))
            if name and indexed.get('fullyQualifiedName', name) != name:
                raise ReportError("Inconsistent SARIF logical location")
            if name:
                self._charge_path(name)
                identity['symbolId'] = name
        context = mapping(physical.get('contextRegion', {}))
        snippet = text(mapping(context.get('snippet', {})).get('text'), 65536)
        if snippet:
            normalized = snippet.replace('\r\n', '\n').replace('\r', '\n')
            identity['contextHash'] = sha256(normalized.encode()).hexdigest()
        return identity

    def position(self, location: dict) -> dict:
        """
        Normalize one SARIF location to one-based coordinates or zero when unknown.

        An absent or unmappable URI never borrows a name from another location.
        """
        physical = mapping(location.get('physicalLocation', {}))
        artifact = mapping(physical.get('artifactLocation', {}))
        indexed = table_entry(self.artifacts, artifact.get('index'))
        file = self.paths.resolve(artifact) if 'uri' in artifact else indexed.get('file', '')
        self._charge_path(file)
        if indexed and file != indexed['file']:
            raise ReportError("Inconsistent SARIF artifact reference")
        region = mapping(physical.get('region', {}))
        result = {'file': file, 'sha256': self.hashes.get(file, ''), 'columnKind': self.column_kind,
                  'line': coordinate(region.get('startLine')), 'column': coordinate(region.get('startColumn')),
                  'endLine': coordinate(region.get('endLine')), 'endColumn': coordinate(region.get('endColumn')),
                  'message': message_text(location), 'id': _optional_index(location.get('id'))}
        if 'logicalLocations' in location or 'contextRegion' in physical:
            result.update(self._identity(location, physical))
        if not file:
            result['pathIssue'] = 'unmapped' if artifact else 'missing'
        if result['endLine'] and result['endLine'] < result['line']:
            raise ReportError("Invalid SARIF line range")
        if (result['endLine'] in (0, result['line']) and result['endColumn']
                and result['endColumn'] < result['column']):
            raise ReportError("Invalid SARIF column range")
        return result

    def code_flows(self, result: dict) -> list:
        """
        Keep the result's ordered analyzer flows separate from relatedLocations.

        Thread boundaries and duplicate steps preserve the analyzer's evidence.
        """
        flows = []
        for flow in records(result, 'codeFlows'):
            threads = []
            for thread in records(flow, 'threadFlows', required=True):
                steps = []
                for step in records(thread, 'locations', required=True):
                    if 'index' in step:
                        raise ReportError("Indexed thread-flow locations are unsupported")
                    position = self.position(mapping(step.get('location', {})))
                    position['executionOrder'] = _optional_index(step.get('executionOrder'))
                    steps.append(position)
                threads.append({'id': text(thread.get('id')), 'message': message_text(thread), 'locations': steps})
            flows.append({'message': message_text(flow), 'threadFlows': threads})
        return flows
