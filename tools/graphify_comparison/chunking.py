"""
Validate the standalone provider's bounded chunk report before publication.
"""

import json
from pathlib import Path
import re
from hashlib import sha256

VERSION = 'atlas-graphify-chunks-v1'
MAX_REPORT_BYTES = 16 * 1024 * 1024


def _validate_parser_views(value, identities):
    """Fence compatibility metadata to original source hashes and bounded coordinate maps."""
    policies = {'swift': ('swift-optional-cast-coalescing-v3', 'swift-effect-condition-v2'),
                'c': ('c11-atomic-scalar-v1', 'c-conditional-initializer-v1', 'c-pg-list-iteration-v1'),
                'csharp': ('csharp-contextual-syntax-v1',),
                'java': ('java-flexible-this-constructor-v1',),
                'typescript': ('tsx-text-ampersand-v1',),
                'scala': ('scala-lambda-argument-v1',),
                'metal': ('metal-qualifiers-v1',),
                'cpp': ('v8-cpp-declaration-annotations-v1', 'v8-cpp-header-grammar-v1')}
    suffixes = {'swift': {'.swift'}, 'c': {'.c'}, 'csharp': {'.cs'}, 'java': {'.java'},
                'typescript': {'.tsx'}, 'scala': {'.scala'},
                'metal': {'.metal'}, 'cpp': {'.cc', '.cpp', '.cxx', '.h', '.hpp'}}
    known = {item['file']: item for item in identities}
    versions = ('atlas-parser-views-v5', 'atlas-parser-views-v6', 'atlas-parser-views-v7',
                'atlas-parser-views-v8', 'atlas-parser-views-v9', 'atlas-parser-views-v10', 'atlas-parser-views-v11')
    if (not isinstance(value, dict) or value.get('version') not in versions
            or type(value.get('count')) is not int or not 0 <= value['count'] <= len(known)
            or not isinstance(value.get('files'), list)
            or len(value['files']) != min(value['count'], 256)
            or value.get('truncated') is not (value['count'] > 256)):
        raise ValueError('Invalid parser adaptation report')
    seen = set()
    for record in value['files']:
        if not isinstance(record, dict) or not isinstance(record.get('path'), str):
            raise ValueError('Invalid parser adaptation identity')
        path, language = record['path'], record.get('language')
        identity = known.get(path)
        if (identity is None or path in seen or language not in policies
                or record.get('version') != value['version']
                or record.get('policy') not in policies[language]
                or Path(path).suffix.lower() not in suffixes[language]
                or (language == 'csharp' and value['version'] == 'atlas-parser-views-v5')
                or (language == 'java' and (value['version'] not in versions[2:]
                                            or record.get('extractionFactsPreserved') is not True))
                or (language == 'cpp' and value['version'] not in versions[3:])
                or (language == 'metal' and value['version'] not in versions[4:])
                or ((language in {'typescript', 'scala'} or record.get('policy') == 'c-pg-list-iteration-v1')
                    and value['version'] not in versions[6:])
                or (record.get('policy') == 'c-conditional-initializer-v1' and value['version'] not in versions[5:])
                or record.get('sourceHash') != identity['sha256']
                or not isinstance(record.get('parserViewHash'), str)
                or re.fullmatch(r'[a-f0-9]{64}', record['parserViewHash']) is None
                or record.get('lineOffsetsPreserved') is not True
                or record.get('providerCoordinates') != 'source-lines'):
            raise ValueError('Invalid parser adaptation source evidence')
        edits, insertions = record.get('edits'), record.get('insertions')
        header_retry = record['policy'] == 'v8-cpp-header-grammar-v1'
        if header_retry and (Path(path).suffix.lower() != '.h' or edits != []
                             or record['parserViewHash'] != record['sourceHash']):
            raise ValueError('Invalid original-byte V8 header retry')
        if (not isinstance(edits, list) or not (0 if header_retry else 1) <= len(edits) <= 512
                or not isinstance(insertions, list) or len(insertions) > 128):
            raise ValueError('Invalid parser adaptation bounds')
        if ((language == 'java' and len(edits) > 32)
                or (language == 'scala' and len(edits) % 2)
                or ((language in {'cpp', 'scala', 'typescript'} or record['policy'] == 'c-pg-list-iteration-v1')
                    and len(edits) > 128)):
            raise ValueError('Invalid parser adaptation bounds for language')
        if record['policy'] == 'c-conditional-initializer-v1' and (len(edits) > 128 or len(edits) % 2):
            raise ValueError('Invalid conditional initializer directive pairs')
        previous = -1
        for edit in edits:
            if (not isinstance(edit, dict) or set(edit) != {'startByte', 'endByte'}
                    or type(edit['startByte']) is not int or type(edit['endByte']) is not int
                    or not 0 <= edit['startByte'] < edit['endByte'] <= identity['bytes']
                    or edit['startByte'] < previous
                    or (language == 'scala' and edit['endByte'] - edit['startByte'] != 2)
                    or (language == 'typescript' and edit['endByte'] - edit['startByte'] != 1)
                    or (language == 'java' and edit['endByte'] - edit['startByte'] != 4)):
                raise ValueError('Invalid parser adaptation edit')
            previous = edit['endByte']
        if (any(type(i) is not int or not 0 <= i <= identity['bytes'] for i in insertions)
                or any(a >= b for a, b in zip(insertions, insertions[1:]))
                or record.get('byteOffsetsPreserved') is not (language != 'swift')
                or (language != 'swift' and insertions)
                or (language == 'swift' and insertions != [v for edit in edits for v in (edit['startByte'], edit['endByte'])])):
            raise ValueError('Invalid parser adaptation insertion map')
        seen.add(path)


def _validate_diagnostics(value: dict, files: list[str]) -> None:
    """
    Validate issue identities and completeness arithmetic before snapshot publication.

    Args:
        value: New worker diagnostic section; legacy reports may omit it entirely.
        files: Validated complete relative source inventory from the report.
    Returns:
        None when the bounded report belongs to its declared corpus.
    Raises:
        ValueError: A malformed, excessive or contradictory diagnostic record.
    """
    if not isinstance(value, dict) or value.get('version') != 1:
        raise ValueError('Invalid analysis diagnostic version')
    if value.get('policyVersion') != 'atlas-file-isolation-v1':
        raise ValueError('Unsupported analysis isolation policy')
    names = ('sourceFileCount', 'processedFileCount', 'failedFileCount', 'excludedDataCount', 'errorCount')
    if any(type(value.get(name)) is not int or value[name] < 0 for name in names):
        raise ValueError('Invalid analysis diagnostic counters')
    if (value['sourceFileCount'] != len(files)
            or value['errorCount'] != value['failedFileCount'] + value['excludedDataCount']
            or value['processedFileCount'] + value['errorCount'] != len(files)
            or value.get('analysisStatus') != ('partial' if value['errorCount'] else 'complete')):
        raise ValueError('Contradictory analysis completeness')
    issues = value.get('issues')
    if not isinstance(issues, list) or len(issues) != min(value['errorCount'], 256):
        raise ValueError('Invalid analysis issue bound')
    if value.get('truncated') is not (value['errorCount'] > 256):
        raise ValueError('Invalid analysis issue coverage')
    known, seen = set(files), set()
    for issue in issues:
        path = issue.get('path') if isinstance(issue, dict) else None
        if (path not in known or path in seen or len(path) > 2000
                or issue.get('nodeId') != 'atlas-analysis-error:' + sha256(path.encode()).hexdigest()
                or issue.get('code') not in {'FILE_EXTRACTION_FAILED', 'EMPTY_EXTRACTION', 'GRAMMAR_UNAVAILABLE', 'JSON_CODE_INDEX_LIMIT', 'PARSE_ERROR', 'UNSUPPORTED_SOURCE'}
                or issue.get('severity') != 'error'
                or not isinstance(issue.get('message'), str) or len(issue['message']) > 400):
            raise ValueError('Invalid analysis issue identity')
        seen.add(path)
        alternative = issue.get('alternative')
        if alternative is not None and alternative != {'kind': 'data-map', 'file': path, 'status': 'not-built'}:
            raise ValueError('Invalid diagnostic alternative')


def read_chunk_report(output: Path) -> dict:
    """
    Read bounded provenance; absent/corrupt reports fail a requested chunk build.

    Args:
        output: Server-owned private directory containing graphify-out.
    Returns:
        Validated bounded report, including optional per-file completeness diagnostics.
    Raises:
        ValueError: Report structure, source coverage or issue identity is inconsistent.
        OSError: Report cannot be read.
    """
    path = output / 'graphify-out' / 'atlas-chunks.json'
    with path.open('rb') as source:
        encoded = source.read(MAX_REPORT_BYTES + 1)
    if len(encoded) > MAX_REPORT_BYTES:
        raise ValueError('Graphify chunk report exceeds its byte budget')
    report = json.loads(encoded)
    if not isinstance(report, dict) or report.get('version') != VERSION:
        raise ValueError('Unsupported Graphify chunk report')
    if (report.get('strategy') != 'bounded-extraction-global-resolution'
            or report.get('globalResolution') != 'full-corpus'):
        raise ValueError('Invalid Graphify chunk resolution contract')
    chunks = report.get('chunks')
    if (not isinstance(chunks, list) or type(report.get('chunkCount')) is not int
            or report['chunkCount'] != len(chunks)):
        raise ValueError('Invalid Graphify chunk count')
    if type(report.get('fileCount')) is not int or report['fileCount'] < 0:
        raise ValueError('Invalid Graphify source count')
    files = []
    for chunk in chunks:
        if (not isinstance(chunk, dict) or not isinstance(chunk.get('files'), list)
                or not chunk['files'] or type(chunk.get('bytes')) is not int
                or chunk['bytes'] < 0 or not isinstance(chunk.get('id'), str)
                or re.fullmatch(r'[a-f0-9]{64}', chunk['id']) is None):
            raise ValueError('Invalid Graphify chunk descriptor')
        for filename in chunk['files']:
            if (not isinstance(filename, str) or not filename or '\x00' in filename
                    or Path(filename).is_absolute() or '..' in Path(filename).parts):
                raise ValueError('Invalid Graphify chunk source identity')
            files.append(filename)
    if len(files) != report.get('fileCount') or len(files) != len(set(files)):
        raise ValueError('Graphify chunk files must cover the detected corpus exactly once')
    if 'analysisDiagnostics' in report:
        _validate_diagnostics(report['analysisDiagnostics'], files)
    identities = report.get('sourceFiles')
    if identities is not None:
        if not isinstance(identities, list) or len(identities) != len(files):
            raise ValueError('Invalid captured source identities')
        seen, known = set(), set(files)
        for item in identities:
            if (not isinstance(item, dict) or set(item) != {'file', 'bytes', 'sha256'}
                    or not isinstance(item.get('file'), str)
                    or item['file'] not in known or item['file'] in seen
                    or type(item.get('bytes')) is not int or item['bytes'] < 0
                    or not isinstance(item.get('sha256'), str)
                    or re.fullmatch(r'[a-f0-9]{64}', item['sha256']) is None):
                raise ValueError('Invalid captured source identity')
            seen.add(item['file'])
        fingerprint = sha256(json.dumps(identities, sort_keys=True).encode()).hexdigest()
        if fingerprint != report.get('sourceFingerprint'):
            raise ValueError('Captured source fingerprint mismatch')
    if 'parseErrorIndices' in report:
        _validate_parse_indices(report, identities)
    if 'parserAdaptations' in report:
        _validate_parser_views(report['parserAdaptations'], identities or [])
    return report


def _validate_parse_indices(report, identities):
    """Bind the uncapped parse-error inventory to the sampled issues and failure count."""
    indices = report['parseErrorIndices']
    diagnostics = report.get('analysisDiagnostics')
    if (identities is None or not diagnostics or not isinstance(indices, list)
            or len(indices) > diagnostics['failedFileCount']):
        raise ValueError('Invalid parse error inventory')
    previous = -1
    paths = set()
    for index in indices:
        if type(index) is not int or not previous < index < len(identities):
            raise ValueError('Invalid parse error position')
        previous = index
        paths.add(identities[index]['file'])
    other_failures = 0
    for issue in diagnostics['issues']:
        if issue['code'] != 'PARSE_ERROR' and not issue.get('excludedData'):
            other_failures += 1
        if (issue['path'] in paths) != (issue['code'] == 'PARSE_ERROR'):
            raise ValueError('Contradictory parse error inventory')
    if len(indices) + other_failures > diagnostics['failedFileCount']:
        raise ValueError('Excess parse error positions for the failure count')
