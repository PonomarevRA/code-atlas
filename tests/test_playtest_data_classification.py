"""Large journal reports are deferred data without hiding config or syntax failures."""
import json
from pathlib import Path
import runpy
import pytest

POLICY = runpy.run_path(str(Path(__file__).parents[1] / 'resources/integrations/graphify/analysis_issues.py'))


def report():
    """
    Return a synthetic envelope with a nested step array and a bounded large field.
    Returns:
        Synthetic journal envelope with a nested steps array.
    """
    return {'summary': {}, 'sha256': {}, 'boardSha256': 'a' * 64,
            'journal': {'schemaVersion': 'journal/v1', 'steps': [{'note': 'x' * 1048576}]}}


@pytest.mark.parametrize('name,mutation,excluded', [
    ('playtests/match.json', None, True),
    ('playtests/package.json', None, False),
    ('playtests/appsettings.Production.json', None, False),
    ('source/match.json', None, False),
    ('playtests/unknown.json', 'extra-key', False),
    ('playtests/not-steps.json', 'no-steps', False),
    ('playtests/not-journal.json', 'no-journal', False),
    ('playtests/bad.json', 'malformed', False),
])
def test_journal_data_has_narrow_provenance(tmp_path, name, mutation, excluded):
    """
    Recognized artifacts are deferred; malformed/config/unknown sources stay failed.

    Args:
        tmp_path: Isolated pytest directory; registered projects and maps are untouched.
        name: Relative synthetic report or configuration filename.
        mutation: Selected malformed or unfamiliar-envelope variation, or None.
        excluded: Expected verified deferred-data classification.
    Returns:
        None; assertions verify the documented contract or raise on a mismatch.
    """
    value = report()
    if mutation == 'extra-key':
        value['dependencies'] = {}
    elif mutation == 'no-steps':
        value['journal']['steps'] = {}
    elif mutation == 'no-journal':
        value['journal'] = []
    content = json.dumps(value).encode()
    if mutation == 'malformed':
        content = content[:-1]
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    issue = POLICY['file_issue'](path, tmp_path, {'error': 'json file too large to index'})
    assert bool(issue.get('excludedData')) is excluded
    assert issue['code'] == 'JSON_CODE_INDEX_LIMIT'
    assert issue['severity'] == 'error'
    assert issue['alternative'] == {'kind': 'data-map', 'file': name, 'status': 'not-built'}


def test_unrelated_parser_failure_is_never_reclassified(tmp_path):
    """
    An artifact path does not turn an actual parser failure into deferred data.

    Args:
        tmp_path: Isolated pytest directory; registered projects and maps are untouched.
    Returns:
        None; assertions verify the documented contract or raise on a mismatch.
    """
    path = tmp_path / 'playtests' / 'match.json'
    path.parent.mkdir()
    path.write_text(json.dumps(report()))
    issue = POLICY['file_issue'](path, tmp_path, {'error': 'parse failure'})
    assert issue['code'] == 'FILE_EXTRACTION_FAILED'
    assert not issue.get('excludedData')
