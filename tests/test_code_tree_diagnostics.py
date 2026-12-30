"""Native event, file, issue and stream failure counts describe different populations."""

import pytest
from atlas.code_tree_adapter import CodeTreeError, _check_coverage


def coverage(report):
    """Include a separate input failure excluded from the native stream."""
    providers = {'user-demo': {'files': 3, 'errors': 3}}
    native = {'providers': providers, 'diagnostics': report}
    result = dict(failedFileCount=1, processedFileCount=3, errorCount=1, issues=[], truncated=False)
    _check_coverage({'metadata': {'codeTree': native}, 'nodes': []}, {'a', 'b', 'c'}, result)
    return result


def sample():
    """A provider outside Atlas's built-in registry rejected two files."""
    return dict(errorCount=3, failedFileCount=2, truncated=False, issues=[
        dict(path='a', provider='user-demo', code='ANALYSIS', count=2, column=4, line=1, source='private'),
        dict(path='b', provider='user-demo', code='ANALYSIS', count=1)])


def test_counts_and_truncation():
    """Do not count a second event twice or expose arbitrary data from a parser."""
    report = sample()
    result = coverage(report)
    assert result['errorCount'] == 4 and result['failedFileCount'] == 3
    assert result['processedFileCount'] == 1 and len(result['issues']) == 2
    assert 'private' not in str(result)
    report['issues'].pop()
    report['truncated'] = True
    limited = coverage(report)
    assert limited['truncated'] and limited['failedFileCount'] == 3 and len(limited['issues']) == 1
    legacy = coverage(None)
    assert legacy['nativeDetails'] == 'unavailable'
    assert legacy['failedFileCount'] is legacy['processedFileCount'] is None


@pytest.mark.parametrize('corruption', [dict(path='../outside'), dict(path='b'), dict(count=1),
                                        dict(line=True), dict(provider='unknown'), dict(code='bad text')])
def test_contract_rejects_inconsistent_issue(corruption):
    """Reject an unowned path, duplicate file, missing event or malformed evidence."""
    report = sample()
    report['issues'][0].update(corruption)
    with pytest.raises(CodeTreeError):
        coverage(report)


def test_native_reason_is_bounded_and_preserves_legacy_code():
    """Keep provider codes stable and reject source fragments disguised as causes."""
    report = sample()
    report['issues'][0]['reason'] = 'CPP_ACTIVE_ERROR'
    issue = coverage(report)['issues'][0]
    assert issue['code'] == 'ANALYSIS' and issue['reason'] == 'CPP_ACTIVE_ERROR'
    report['issues'][0]['reason'] = '#error source'
    with pytest.raises(CodeTreeError):
        coverage(report)


def test_input_coordinates_and_sample(tmp_path):
    """Byte offsets count original bytes while columns count UTF-16 units after CRLF."""
    import io
    from atlas.analysis_diagnostics import issue_sample
    from atlas.code_tree_adapter import _send_files

    raw = 'private\r\n🐘'.encode()
    (tmp_path / 'a.sql').write_bytes(raw + b'\xff')
    _, diagnostics = _send_files(io.BytesIO(), tmp_path, dict(files=['a.sql'], truncated=False))
    issue = issue_sample(diagnostics)['issues'][0]
    assert issue['reason'] == 'INVALID_ENCODING' and issue['byteOffset'] == len(raw)
    assert (issue['line'], issue['column']) == (2, 3)
    assert 'private' not in str(diagnostics)
