"""Regression tests for occurrence matching, coverage evidence and the non-blocking CI tool."""

import json
import subprocess
import sys

import pytest

from atlas.external_reports import ReportError, compare_reports, parse_report


def _diagnostic(name, line=1, file='File.cs', rule='R'):
    """
    Make one synthetic site with a stable fingerprint independent of line and file.
    """
    return {'ruleId': rule, 'message': {'text': name}, 'fingerprints': {'id/v1': name},
            'locations': [{'physicalLocation': {'artifactLocation': {'uri': file},
                                                'region': {'startLine': line}}}]}


def _sarif(*findings, tool='Analyzer', version='1', success=True, enabled=True, **extra):
    """
    Serialize a synthetic invocation, allowing explicit failures and rule changes.
    """
    run = {'tool': {'driver': {'name': tool, 'version': version,
                               'rules': [{'id': 'R', 'defaultConfiguration': {'enabled': enabled}}]}},
           'results': findings, 'invocations': [{'executionSuccessful': success}], **extra}
    return json.dumps({'version': '2.1.0', 'runs': [run]}).encode()


def _report(*findings, **options):
    """
    Add a trusted test manifest after parsing. An analyzer cannot attest its own scope.
    """
    parsed = parse_report(_sarif(*findings, **options))
    parsed['coverage'] = {'complete': True, 'profile': 'test', 'files': ['File.cs'], 'rules': ['R']}
    return parsed


def test_shift_add_fix_return():
    """Count a return separately from a first occurrence and include it in newCount."""
    initial = _report(_diagnostic('A'))
    moved = _report(_diagnostic('A', 30))
    extra = _report(_diagnostic('A', 30), _diagnostic('B', 32))
    fixed = _report(_diagnostic('A', 30))
    returned = _report(_diagnostic('A', 31), _diagnostic('B', 33))
    runs = [initial, moved, extra, fixed, returned]
    diffs = [compare_reports(runs[i], runs[i + 1], history=runs[:i]) for i in range(4)]
    assert [diff['newCount'] for diff in diffs] == [0, 1, 0, 1]
    assert [diff['counts']['known'] for diff in diffs] == [1, 1, 1, 1]
    assert diffs[2]['counts']['fixed'] == 1
    assert diffs[3]['counts']['returned'] == 1 and diffs[3]['counts']['new'] == 0


@pytest.mark.parametrize('options,manifest,reason', [
    ({'tool': 'Other'}, {}, 'missing-or-ambiguous-run'), ({'success': False}, {}, 'failed-run'),
    ({'properties': {'partial': True}}, {}, 'failed-run'),
    ({'properties': {'filters': ['warnings']}}, {}, 'changed-tool-or-settings'),
    ({'invocations': [{'executionSuccessful': True, 'ruleConfigurationOverrides': [
        {'descriptor': {'id': 'R'}, 'configuration': {'enabled': False}}]}]}, {}, 'changed-tool-or-settings'),
    ({'enabled': False}, {}, 'rule-not-covered'), ({'version': '2'}, {}, 'changed-tool-or-settings'),
    ({}, {'complete': False}, 'unconfirmed-coverage'), ({}, {'files': []}, 'file-not-covered'),
    ({}, {'rules': []}, 'rule-not-covered'), ({}, {'profile': 'new-filter'}, 'changed-profile'),
    ({}, {'profile': ''}, 'unconfirmed-coverage'),
    ({'invocations': [{'executionSuccessful': True, 'toolExecutionNotifications': [{'level': 'error'}]}]},
     {}, 'failed-run'),
])
def test_no_false_closures(options, manifest, reason):
    """An empty result list does not prove a repair when scope is missing or changed."""
    current = _report(**options)
    current['coverage'].update(manifest)
    diff = compare_reports(_report(_diagnostic('A')), current)
    assert diff['counts']['fixed'] == 0 and diff['counts']['incomparable'] == 1
    assert diff['items'][0]['reason'] == reason


def test_untrusted_report_cannot_assert_coverage():
    """Ignore vendor-provided complete flags, and require a trusted baseline too."""
    initial = _report(_diagnostic('A'))
    raw = json.loads(_sarif())
    raw['coverage'] = initial['coverage']
    other = parse_report(json.dumps(raw).encode())
    assert 'coverage' not in other and compare_reports(initial, other)['counts']['fixed'] == 0
    del initial['coverage']
    assert compare_reports(initial, _report())['counts']['fixed'] == 0


def test_renames_and_independent_tool_and_rule_namespaces():
    """Only a stable fingerprint within one tool and rule can follow a renamed file."""
    before = _report(_diagnostic('a'))
    assert compare_reports(before, _report(_diagnostic('a', 40, 'New.cs')))['counts']['known'] == 1
    for other in (_report(_diagnostic('a'), tool='Different'), _report(_diagnostic('a', rule='S'))):
        diff = compare_reports(before, other)
        assert diff['counts']['known'] == 0 and diff['counts']['new'] == 1


def test_changed_identity_is_not_a_repair():
    """Conflicting fingerprints cannot be merged through similar position or message."""
    changed = _diagnostic('a')
    changed['fingerprints']['id/v1'] = 'new'
    diff = compare_reports(_report(_diagnostic('a')), _report(changed))
    assert diff['counts']['incomparable'] == 2 and diff['counts']['fixed'] == 0


def test_collision_retains_all_occurrences():
    """A fingerprint collision with one surviving occurrence must not close the second."""
    before = _report(_diagnostic('a', 1), _diagnostic('a', 10))
    after = _report(_diagnostic('a', 1))
    assert compare_reports(before, before)['counts']['known'] == 2
    diff = compare_reports(before, after)
    assert diff['counts']['incomparable'] == 3 and diff['counts']['fixed'] == 0
    assert {i['beforeId'] for i in diff['items'] if i['beforeId']} == {f['id'] for f in before['findings']}


def test_partial_fingerprints_and_suppression_statuses():
    """Accepted suppression changes state. A rejected request is still active."""
    site = _diagnostic('a')
    site['partialFingerprints'] = site.pop('fingerprints')
    before = _report(site)
    site['suppressions'] = [{'kind': 'external', 'status': 'accepted'}]
    hidden = _report(site)
    assert compare_reports(before, hidden)['counts']['suppressed'] == 1
    assert compare_reports(hidden, _report())['counts']['fixed'] == 0
    site['suppressions'][0]['status'] = 'rejected'
    active = _report(site)
    assert compare_reports(before, active)['counts']['known'] == 1
    assert compare_reports(hidden, active)['counts']['returned'] == 1


def test_no_fingerprint_fallback_is_path_sensitive():
    """Roslyn-style notices can shift lines, but a new path needs stronger identity."""
    site = _diagnostic('A')
    del site['fingerprints']
    before = _report(site)
    position = site['locations'][0]['physicalLocation']
    position['region']['startLine'] = 999
    assert compare_reports(before, _report(site))['counts']['known'] == 1
    position['artifactLocation']['uri'] = 'other.cs'
    assert compare_reports(before, _report(site))['counts']['incomparable'] == 2


def test_graph_and_malformed_coverage_rejected():
    """The CI entrypoint accepts normalized SARIF pairs only."""
    graph = parse_report(b'{"nodes":[],"links":[]}')
    with pytest.raises(ReportError):
        compare_reports(graph, _report())
    broken = _report()
    broken['coverage']['files'] = 'File.cs'
    with pytest.raises(ReportError):
        compare_reports(broken, _report())


def test_ci_reports_only_ids_and_exits_zero_for_new_findings(tmp_path):
    """Exercise the actual module including history, coverage and malformed input."""
    before, after, manifest = tmp_path/'before.sarif', tmp_path/'after.sarif', tmp_path/'coverage.json'
    before.write_bytes(_sarif())
    after.write_bytes(_sarif(_diagnostic('sensitive-value')))
    manifest.write_text(json.dumps(_report()['coverage']))
    command = [sys.executable, '-m', 'atlas.external_reports']
    observed = subprocess.run([*command, before, after], capture_output=True, check=True)
    assert json.loads(observed.stdout)['newCount'] == 1 and b'sensitive-value' not in observed.stdout
    history = subprocess.run([*command, before, after, '--history', after], capture_output=True, check=True)
    assert json.loads(history.stdout)['counts']['returned'] == 1
    fixed = subprocess.run([*command, after, before, '--before-coverage', manifest, '--after-coverage', manifest],
                           capture_output=True, check=True)
    assert json.loads(fixed.stdout)['counts']['fixed'] == 1
    blocked = subprocess.run([*command, before, after, '--fail-on-new'], capture_output=True)
    assert blocked.returncode == 1 and json.loads(blocked.stdout)['newCount'] == 1
    returned = subprocess.run([*command, before, after, '--history', after, '--fail-on-new'], capture_output=True)
    assert returned.returncode == 1 and json.loads(returned.stdout)['counts']['returned'] == 1
    unchanged = subprocess.run([*command, after, after, '--fail-on-new'], capture_output=True)
    assert unchanged.returncode == 0
    after.write_bytes(b'invalid')
    error = subprocess.run([*command, before, after], capture_output=True)
    assert error.returncode == 2 and not error.stdout and str(after).encode() not in error.stderr


def test_logical_symbol_and_source_context_disambiguate_diagnostics():
    """Use a symbol and context digest without exposing the analyzer's source text."""
    site = _diagnostic('A')
    del site['fingerprints']
    location = site['locations'][0]
    location['logicalLocations'] = [{'index': 0}]
    physical = location['physicalLocation']
    physical['contextRegion'] = {'snippet': {'text': 'private-code\r\n'}}
    baseline = _report(site, logicalLocations=[{'fullyQualifiedName': 'Example.Read'}])
    assert baseline['findings'][0]['symbolId'] == 'Example.Read'
    assert 'private-code' not in json.dumps(baseline)
    physical['region']['startLine'] += 1
    physical['contextRegion']['snippet']['text'] = 'private-code\n'
    same = _report(site, logicalLocations=[{'fullyQualifiedName': 'Example.Read'}])
    other = _report(site, logicalLocations=[{'fullyQualifiedName': 'Example.Write'}])
    assert compare_reports(baseline, same)['counts']['known'] == 1
    assert compare_reports(baseline, other)['counts']['incomparable'] == 2


def test_collision_on_another_key_prevents_unconfirmed_fix():
    """Changed and collided identities cannot establish which occurrence disappeared."""
    before = _report(_diagnostic('one', 1), _diagnostic('two', 2))
    after = _report(_diagnostic('two', 1), _diagnostic('two', 2))
    diff = compare_reports(before, after)
    assert diff['counts']['fixed'] == 0 and diff['counts']['incomparable'] == 4


@pytest.mark.parametrize('reverse', [False, True])
def test_duplicate_suppression_is_order_independent_in_ci(tmp_path, reverse):
    """Equal occurrences keep their own suppression even when input order changes."""
    active, hidden = _diagnostic('A'), _diagnostic('A')
    hidden['suppressions'] = [{'kind': 'external', 'status': 'accepted'}]
    first = tmp_path / 'first.sarif'
    second = tmp_path / 'second.sarif'
    first.write_bytes(_sarif(active, hidden))
    second.write_bytes(_sarif(hidden, active) if reverse else first.read_bytes())
    for before, after in ((first, second), (second, first)):
        check = subprocess.run([sys.executable, '-m', 'atlas.external_reports', before, after, '--fail-on-new'],
                               capture_output=True)
        result = json.loads(check.stdout)
        assert result['counts']['known'] == result['counts']['suppressed'] == 1
        assert result['counts']['returned'] == result['newCount'] == check.returncode == 0


@pytest.mark.parametrize('failure', [
    {'executionSuccessful': False},
    {'executionSuccessful': True, 'toolExecutionNotifications': [{'level': 'error'}]},
    {'executionSuccessful': True, 'toolConfigurationNotifications': [{'level': 'error'}]},
])
@pytest.mark.parametrize('failed_baseline', [False, True])
def test_conversion_failure_blocks_confirmed_absence(failure, failed_baseline):
    """Both conversions must be free of reported failures despite complete coverage."""
    converter = {'driver': {'name': 'Synthetic converter', 'version': '1'}}
    good = {'tool': converter, 'invocation': {'executionSuccessful': True}}
    bad = {'tool': converter, 'invocation': failure}
    before = _report(_diagnostic('A'), conversion=bad if failed_baseline else good)
    after = _report(conversion=good if failed_baseline else bad)
    result = compare_reports(before, after)
    assert result['counts']['fixed'] == 0 and result['counts']['incomparable'] == 1
    assert result['items'][0]['reason'] == 'failed-run'


@pytest.mark.parametrize('bad_side', ['historical', 'current'])
def test_history_does_not_confirm_duplicate_returns(bad_side):
    """A historical match needs a unique occurrence on both sides."""
    one = _report(_diagnostic('A'))
    two = _report(_diagnostic('A'), _diagnostic('A'))
    previous, current = (one, two) if bad_side == 'current' else (two, one)
    result = compare_reports(_report(), current, history=[previous])
    assert result['counts']['returned'] == 0
    assert not any(item['reason'] == 'historical-match' for item in result['items'])


def test_history_cannot_match_unbound_context_or_ambiguous_run():
    """Apply the baseline constraints to empty paths and repeated tool invocations."""
    unbound = _diagnostic('A')
    del unbound['fingerprints'], unbound['locations']
    report = _report(unbound)
    assert compare_reports(_report(), report, history=[report])['counts']['returned'] == 0
    two_runs = json.loads(_sarif(_diagnostic('A')))
    two_runs['runs'].extend(json.loads(_sarif())['runs'])
    multi = parse_report(json.dumps(two_runs).encode())
    single = _report(_diagnostic('A'))
    for old, new in ((multi, single), (single, multi)):
        assert compare_reports(_report(), new, history=[old])['counts']['returned'] == 0


@pytest.mark.parametrize('message,file', [('B', 'Y.cs'), ('A', 'Y.cs'), ('B', 'X.cs')])
def test_partial_line_hash_requires_matching_context(message, file):
    """A line hash alone cannot prove a match between different files or messages."""
    original = _diagnostic('A', 1, 'X.cs')
    moved = _diagnostic('A', 8, 'X.cs')
    other = _diagnostic(message, 8, file)
    for item in (original, moved, other):
        del item['fingerprints']
        item['partialFingerprints'] = {'primaryLocationLineHash/v1': 'same-line'}
    before, changed = _report(original), _report(other)
    assert compare_reports(before, _report(moved))['counts']['known'] == 1
    diff = compare_reports(before, changed)
    assert diff['counts']['known'] == 0 and diff['counts']['incomparable'] == 2
    assert compare_reports(_report(), changed, history=[before])['counts']['returned'] == 0
    original['fingerprints'] = other['fingerprints'] = {'stable/v1': 'full-id'}
    assert compare_reports(_report(original), _report(other))['counts']['known'] == 1


def _converter():
    """Provide a synthetic conversion that initially preserves V3080 diagnostics."""
    rules = [{'id': 'V3080', 'defaultConfiguration': {'enabled': True}}]
    return {'tool': {'driver': {'name': 'Synthetic converter', 'rules': rules}},
            'invocation': {'executionSuccessful': True}}


def _override(enabled):
    """Build an explicit runtime override of the converter's V3080 default."""
    return {'descriptor': {'id': 'V3080'}, 'configuration': {'enabled': enabled}}


@pytest.mark.parametrize('disabled', [True, False])
def test_conversion_rule_filter_in_api_and_cli(tmp_path, disabled):
    """R5. With equal manifests only unchanged, enabled settings prove a repair."""
    converter = _converter()
    if disabled:
        converter['invocation']['ruleConfigurationOverrides'] = [_override(False)]
    baseline = _sarif(_diagnostic('Possible null', rule='V3080'), tool='PVS-Studio', conversion=_converter())
    current = _sarif(tool='PVS-Studio', conversion=converter)
    manifest = {'complete': True, 'profile': 'same', 'rules': ['V3080'], 'files': ['File.cs']}
    before, after = parse_report(baseline), parse_report(current)
    before['coverage'] = after['coverage'] = manifest
    diff = compare_reports(before, after)
    first, second, scope = tmp_path/'before.sarif', tmp_path/'after.sarif', tmp_path/'scope.json'
    first.write_bytes(baseline)
    second.write_bytes(current)
    scope.write_text(json.dumps(manifest))
    process = subprocess.run([sys.executable, '-m', 'atlas.external_reports', first, second,
                              '--before-coverage', scope, '--after-coverage', scope, '--fail-on-new'],
                             capture_output=True, check=True)
    assert json.loads(process.stdout) == diff
    assert diff['counts']['fixed'] == int(not disabled)
    assert diff['counts']['incomparable'] == int(disabled)
    old_settings = before['metadata']['runs'][0]['settingsDigest']
    new_settings = after['metadata']['runs'][0]['settingsDigest']
    assert (old_settings != new_settings) == disabled


@pytest.mark.parametrize('setting', [
    {'ruleConfigurationOverrides': [_override(False)]},
    {'notificationConfigurationOverrides': [_override(False)]},
    {'properties': {'filters': ['errors-only']}},
    {'arguments': ['--filter', 'high']},
    {'commandLine': 'converter --only-errors'},
    {'responseFiles': [{'uri': 'limited.rsp'}]},
])
def test_converter_filter_changes_are_independent_of_analyzer_settings(setting):
    """Moving a setting between the analyzer and converter changes the evidence."""
    converter = _converter()
    converter['invocation'].update(setting)
    initial = _report(_diagnostic('A'), conversion=_converter())
    changed = _report(conversion=converter)
    analyzer_only = _report(_diagnostic('A'), conversion=_converter(),
                            invocations=[{'executionSuccessful': True, **setting}])
    for baseline in (initial, analyzer_only):
        diff = compare_reports(baseline, changed)
        assert diff['counts']['fixed'] == 0 and diff['counts']['incomparable'] == 1


@pytest.mark.parametrize('source', ['driver', 'invocation', 'conversion'])
def test_converter_defaults_and_profile_changes(source):
    """Changes to explicitly declared converter defaults and filters prevent a fix."""
    before = _report(_diagnostic('A'), conversion=_converter())
    converter = _converter()
    if source == 'driver':
        converter['tool']['driver']['rules'][0]['defaultConfiguration']['enabled'] = False
    elif source == 'invocation':
        converter['invocation']['properties'] = {'profile': 'other'}
    else:
        converter['properties'] = {'filters': ['new']}
    assert compare_reports(before, _report(conversion=converter))['counts']['fixed'] == 0


def test_converter_settings_omit_volatile_data_and_redact_commands():
    """A process identifier is irrelevant and raw invocation parameters are private."""
    converter = _converter()
    converter['invocation'].update(commandLine='converter --secret=never-export', processId=1)
    before = _report(_diagnostic('A'), conversion=converter)
    converter['invocation']['processId'] = 2
    after = _report(conversion=converter)
    assert 'never-export' not in json.dumps(before)
    assert compare_reports(before, after)['counts']['fixed'] == 1


@pytest.mark.parametrize('source', ['converter', 'analyzer'])
@pytest.mark.parametrize('descriptor', [{'id': 'R'}, {'index': 0}])
def test_unchanged_disabled_rule_is_not_evidence_of_a_repair(source, descriptor):
    """Explicit exclusions still win over mismatched manifests with a stable digest."""
    override = {'descriptor': descriptor, 'configuration': {'enabled': False}}
    invocation = {'executionSuccessful': True, 'ruleConfigurationOverrides': [override]}
    if source == 'converter':
        converter = _converter()
        converter['tool']['driver']['rules'][0]['id'] = 'R'
        converter['invocation'] = invocation
        options = {'conversion': converter}
    else:
        options = {'invocations': [invocation]}
    diff = compare_reports(_report(_diagnostic('A'), **options), _report(**options))
    assert diff['counts']['fixed'] == 0 and diff['items'][0]['reason'] == 'rule-not-covered'


@pytest.mark.parametrize('stage', ['conversion', 'invocation'])
def test_explicitly_partial_conversion_cannot_prove_absence(stage):
    """A partial conversion may finish successfully but leave out findings."""
    converter = _converter()
    target = converter if stage == 'conversion' else converter['invocation']
    target['properties'] = {'partial': True}
    diff = compare_reports(_report(_diagnostic('A'), conversion=_converter()), _report(conversion=converter))
    assert diff['counts']['fixed'] == 0 and diff['items'][0]['reason'] == 'failed-run'


@pytest.mark.parametrize('baseline,current,expected,ordinary', [
    ('A', 'BC', 3, 0),       # Replacement under one rule is ambiguous.
    ('A', 'ABC', 1, 1),      # The original is present and two occurrences are new.
    ('A', 'BB', 3, 0),       # Duplicates do not establish identity.
    ('A', 'BCZ', 3, 1),      # A separate new rule does not hide an ambiguous one.
])
def test_ci_incomparable_exit_policy(tmp_path, baseline, current, expected, ordinary):
    """Changing exit policy must leave the comparison, counts and reasons identical."""
    before, after = tmp_path / 'before', tmp_path / 'after'
    before.write_bytes(_sarif(*[_diagnostic(c) for c in baseline]))
    after.write_bytes(_sarif(*[_diagnostic(c, i + 1, rule='Z' if c == 'Z' else 'R')
                               for i, c in enumerate(current)]))
    cmd = [sys.executable, '-m', 'atlas.external_reports', before, after]
    default = subprocess.run(cmd, capture_output=True, check=True)
    compatible = subprocess.run([*cmd, '--fail-on-new'], capture_output=True)
    strict = subprocess.run([*cmd, '--fail-on-new', '--fail-on-incomparable'], capture_output=True)
    assert compatible.returncode == ordinary and strict.returncode == expected
    assert default.stdout == strict.stdout == compatible.stdout
    assert json.loads(strict.stdout)['counts']['incomparable'] == (3 if expected == 3 else 0)


@pytest.mark.parametrize('case,expected', [
    ('changed-profile', 3), ('partial', 3), ('suppressed', 0), ('malformed', 2), ('new', 0),
])
def test_ci_incomparable_only(tmp_path, case, expected):
    """An optional gate on uncertain comparisons must distinguish suppression and bad input."""
    before, after = tmp_path / 'before', tmp_path / 'after'
    first, last = tmp_path / 'first', tmp_path / 'last'
    site = _diagnostic('A')
    before.write_bytes(_sarif(site))
    after.write_bytes(_sarif())
    if case == 'suppressed':
        site['suppressions'] = [{'kind': 'external', 'status': 'accepted'}]
        after.write_bytes(_sarif(site))
    elif case == 'malformed':
        after.write_bytes(b'not a report')
    elif case == 'new':
        before, after = after, before
    scope = _report()['coverage']
    first.write_text(json.dumps(scope))
    if case == 'changed-profile':
        scope['profile'] = 'different'
    if case == 'partial':
        scope['complete'] = False
    last.write_text(json.dumps(scope))
    proc = subprocess.run([sys.executable, '-m', 'atlas.external_reports', before, after,
                           '--before-coverage', first, '--after-coverage', last,
                           '--fail-on-incomparable'], capture_output=True)
    assert proc.returncode == expected
    if case == 'malformed':
        assert not proc.stdout
    else:
        assert json.loads(proc.stdout)['counts']['incomparable'] == int(expected == 3)
