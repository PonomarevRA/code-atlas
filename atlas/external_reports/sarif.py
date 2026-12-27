"""Project supported SARIF 2.1.0 runs to bounded, offline diagnostic evidence."""

from hashlib import sha256
import json
from urllib.parse import urlsplit

from .limits import MAX_RECORDS, MAX_REPORT_BYTES, ReportError, identifier, mapping, records, text
from .locations import Locations, message_text, table_entry


def _version(driver: dict) -> str:
    """
    Prefer the driver's exact version label and retain a semantic version fallback.
    """
    return text(driver.get('version') or driver.get('semanticVersion'))


def _help_uri(rule: dict) -> str:
    """
    Keep only printable HTTP(S) documentation links from rule metadata.
    """
    uri = text(rule.get('helpUri'))
    try:
        parts = urlsplit(uri)
        if (uri.isprintable() and parts.scheme in ('http', 'https') and parts.hostname
                and parts.username is None and '\\' not in uri):
            return uri
    except ValueError:
        pass
    return ''


def _rules(driver: dict) -> tuple[list, dict]:
    """
    Build ordered and ID-based indexes of driver rules without inferring coverage.
    """
    ordered, indexed = [], {}
    for rule in records(driver, 'rules'):
        key = identifier(rule.get('id'))
        if key in indexed:
            raise ReportError("Duplicate SARIF rule ID")
        defaults = mapping(rule.get('defaultConfiguration', {}))
        item = {'id': key, 'helpUri': _help_uri(rule), 'level': text(defaults.get('level')),
                'enabled': defaults.get('enabled', True)}
        if type(item['enabled']) is not bool:
            raise ReportError("Invalid rule enablement")
        ordered.append(item)
        indexed[key] = item
    return ordered, indexed


def _rule(result: dict, ordered: list, indexed: dict) -> dict:
    """
    Resolve a result by rule index or ID and reject contradictory references.
    """
    descriptor = mapping(result.get('rule', {}))
    if 'toolComponent' in descriptor:
        raise ReportError("SARIF extension rule references are unsupported")
    first = table_entry(ordered, result.get('ruleIndex'))
    second = table_entry(ordered, descriptor.get('index'))
    key = identifier(result.get('ruleId') or descriptor.get('id') or (first or second).get('id'))
    for reference in (first, second, descriptor):
        if reference.get('id', key) != key:
            raise ReportError("Inconsistent SARIF rule reference")
    return indexed.get(key, {'id': key})


def _incomplete(source: dict) -> bool:
    """
    Detect an explicit report of incomplete analysis or conversion at any stage.
    """
    properties = mapping(source.get('properties', {}))
    return (properties.get('partial') is True or properties.get('complete') is False
            or properties.get('analysisStatus') in ('failed', 'partial', 'incomplete'))


def _success(run: dict) -> bool | None:
    """
    Account for failures in both the analyzer and its optional conversion.

    Success of a converter alone cannot establish success of the underlying analysis.
    """
    invocations = records(run, 'invocations')
    conversion = mapping(run.get('conversion', {}))
    if _incomplete(run) or _incomplete(conversion):
        return False
    complete = bool(invocations)
    if 'invocation' in conversion:
        invocations = [*invocations, mapping(conversion['invocation'])]
    for invocation in invocations:
        state = invocation.get('executionSuccessful')
        if state is False or _incomplete(invocation):
            return False
        if state is not None and type(state) is not bool:
            raise ReportError("Invalid invocation state")
        if state is not True:
            complete = False
        for field in ('toolExecutionNotifications', 'toolConfigurationNotifications'):
            if any(item.get('level') == 'error' for item in records(invocation, field)):
                return False
    return True if complete else None


def _filters(source: dict) -> dict:
    """
    Select explicit coverage settings without volatile process or machine metadata.
    """
    properties = mapping(source.get('properties', {}))
    selected = ('filters', 'profile', 'platform', 'targetFramework', 'project')
    return {name: properties[name] for name in selected if name in properties}


def _stage_settings(stage: dict, invocations: list, disabled: set) -> dict:
    """
    Collect settings for one producer and preserve individual invocation boundaries.

    Args:
        stage: SARIF run or its conversion object.
        invocations: Only the invocations belonging to this stage.
        disabled: Rule IDs explicitly excluded at either stage, updated in place.
    Returns:
        Temporary digest input. Never store the raw invocation or its command line.
    """
    driver = mapping(mapping(stage.get('tool', {})).get('driver', {}))
    rules = records(driver, 'rules')
    defaults, launches = [], []
    for rule in rules:
        config = mapping(rule.get('defaultConfiguration', {}))
        # Some producers list only rules with results. A title or help URL is
        # not evidence of a changed configuration when a warning disappears.
        if config:
            name = identifier(rule.get('id'))
            defaults.append((name, config))
            if config.get('enabled') is False or config.get('level') == 'none':
                disabled.add(name)
    for invocation in invocations:
        overrides = records(invocation, 'ruleConfigurationOverrides')
        for override in overrides:
            config = mapping(override.get('configuration'))
            if config.get('enabled') is False or config.get('level') == 'none':
                descriptor = mapping(override.get('descriptor'))
                indexed = table_entry(rules, descriptor.get('index'))
                name = descriptor.get('id') or indexed.get('id')
                if name:
                    disabled.add(identifier(name))
        launch = {'filters': _filters(invocation), 'rules': overrides,
                  'notifications': records(invocation, 'notificationConfigurationOverrides')}
        for field in ('arguments', 'commandLine', 'responseFiles'):
            if field in invocation:
                launch[field] = invocation[field]
        launches.append(launch)
    return {'filters': _filters(stage), 'driver': _filters(driver),
            'defaults': defaults, 'invocations': launches}


def _settings(run: dict) -> dict:
    """
    Return a combined settings digest and explicit exclusions for coverage checks.

    Keep analyzer and converter settings separate so an override cannot migrate
    between tools unnoticed. Neither commands nor response file content are run.
    """
    conversion = mapping(run.get('conversion', {}))
    converter = [mapping(conversion['invocation'])] if 'invocation' in conversion else []
    disabled = set()
    settings = {'analyzer': _stage_settings(run, records(run, 'invocations'), disabled),
                'converter': _stage_settings(conversion, converter, disabled),
                'baselineGuid': text(run.get('baselineGuid'))}
    try:
        serialized = json.dumps(settings, sort_keys=True, separators=(',', ':'))
    except RecursionError as exc:
        raise ReportError("Excessively nested analyzer settings") from exc
    return {'settingsDigest': sha256(serialized.encode()).hexdigest(), 'disabledRules': sorted(disabled)}


def _fingerprints(result: dict, key: str) -> dict:
    """
    Retain a small provider fingerprint map under its original key namespace.
    """
    values = mapping(result.get(key, {}))
    if len(values) > 64:
        raise ReportError("Too many SARIF fingerprints")
    return {identifier(name): identifier(value) for name, value in values.items()}


def _suppressions(result: dict) -> list:
    """
    Preserve analyzer decisions and justifications independently from human triage.
    """
    output = []
    for item in records(result, 'suppressions'):
        kind, status = text(item.get('kind')), text(item.get('status'))
        if kind not in ('external', 'inSource') or status not in ('', 'accepted', 'rejected', 'underReview'):
            raise ReportError("Invalid SARIF suppression")
        output.append({'kind': kind, 'status': status,
                       'justification': text(item.get('justification'))})
    return output


def _finding(result: dict, run: dict, rule: dict, resolver: Locations, result_id: str) -> dict:
    """
    Retain all locations and analyzer flows, exposing the first position for binding.

    Args:
        result: One SARIF diagnostic.
        run: Normalized producer metadata for this run.
        rule: Resolved driver rule or standalone rule ID.
        resolver: Artifact and source root mapping for the same run.
        result_id: Unique and stable within the byte-identical report.
    Returns:
        A diagnostic with independent suppression, provenance and original severity.
    """
    if 'message' not in result:
        raise ReportError("Missing SARIF message")
    positions = [resolver.position(loc) for loc in records(result, 'locations')]
    related = [resolver.position(loc) for loc in records(result, 'relatedLocations')]
    primary = positions[0] if positions else resolver.position({})
    level = text(result.get('level') or rule.get('level') or 'warning')
    if level not in ('note', 'warning', 'error', 'none'):
        raise ReportError("Unknown SARIF severity")
    if result.get('kind', 'fail') not in ('fail', 'review', 'open') or result.get('baselineState') == 'absent':
        raise ReportError("Only current SARIF diagnostics are supported")
    return {**primary, 'id': result_id, 'tool': run['tool'], 'runIndex': run['runIndex'],
            'revision': run['revision'], 'ruleId': rule['id'], 'message': message_text(result),
            'severity': level, 'helpUri': rule.get('helpUri', ''), 'locations': positions,
            'relatedLocations': related, 'codeFlows': resolver.code_flows(result),
            'suppressions': _suppressions(result), 'fingerprints': _fingerprints(result, 'fingerprints'),
            'partialFingerprints': _fingerprints(result, 'partialFingerprints')}


def _metadata(run: dict, driver: dict, rules: list, resolver: Locations, index: int) -> dict:
    """
    Record run identity and explicit success, leaving ambiguous source revisions unknown.
    """
    provenance = records(run, 'versionControlProvenance')
    revision = text(provenance[0].get('revisionId')) if len(provenance) == 1 else ''
    converter = mapping(mapping(run.get('conversion', {})).get('tool', {}))
    converter_driver = mapping(converter.get('driver', {}))
    return {'tool': identifier(driver.get('name')), 'version': _version(driver),
            'converter': text(converter_driver.get('name')), 'converterVersion': _version(converter_driver),
            'revision': revision, 'runIndex': index, 'successful': _success(run),
            **_settings(run),
            'artifacts': resolver.artifacts, 'columnKind': resolver.column_kind, 'rules': rules,
            'automationId': text(mapping(run.get('automationDetails', {})).get('id'))}


def _size(item: dict) -> int:
    """
    Measure one projected item to bound expansion of repeated rule and file references.
    """
    return len(json.dumps(item, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


def read_sarif(report: dict, source_root: str, digest: str) -> dict:
    """
    Read every result of every supported SARIF run, or reject the entire import.

    Args:
        report: Decoded SARIF 2.1.0 object.
        source_root: Lexical source prefix for absolute URI resolution.
        digest: SHA-256 hex of the original bytes, used for per-occurrence IDs.
    Returns:
        An ordered list of findings and per-run evidence, with no graph objects.
    Raises:
        ReportError: Unsupported format, invalid data or budget exhaustion.
    """
    runs = records(report, 'runs', required=True)
    if report.get('version') != '2.1.0' or not runs or len(runs) > 512:
        raise ReportError("Expected SARIF 2.1.0 with 1–512 runs")
    metadata, findings = [], []
    budget = 4 * MAX_REPORT_BYTES
    for index, run in enumerate(runs):
        if run.get('externalPropertyFileReferences'):
            raise ReportError("External SARIF property files are unsupported")
        driver = mapping(mapping(run.get('tool')).get('driver'))
        rules, by_id = _rules(driver)
        resolver = Locations(run, source_root)
        info = _metadata(run, driver, rules, resolver, index)
        metadata.append(info)
        budget -= _size(info)
        results = records(run, 'results', required=True)
        if len(findings) + len(results) > MAX_RECORDS or budget < 0:
            raise ReportError("SARIF result budget exceeded")
        for offset, result in enumerate(results):
            rule = _rule(result, rules, by_id)
            result_id = f'{digest[:24]}-{index}-{offset}'
            finding = _finding(result, info, rule, resolver, result_id)
            budget -= _size(finding)
            if budget < 0:
                raise ReportError("Projected report exceeds 128 MiB")
            findings.append(finding)
    return {'format': 'sarif', 'metadata': {'runs': metadata}, 'findings': findings,
            'nodes': [], 'edges': []}
