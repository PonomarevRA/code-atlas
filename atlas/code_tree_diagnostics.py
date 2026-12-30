"""Translate bounded native file failures without guessing file counts from event counts."""

from collections import Counter
from hashlib import sha256
import re

from .analysis_diagnostics import valid_issue_code


MAX_ISSUES = 100


def input_issue(name, error):
    """Describe an unreadable frame without copying its bytes or OS error into the map."""
    issue = dict(path=name, code='CODE_TREE_INPUT',
                 nodeId='ct-error:' + sha256(name.encode()).hexdigest())
    if isinstance(error, UnicodeDecodeError):
        issue.update(reason='INVALID_ENCODING', byteOffset=error.start,
                     message=f'Ошибка декодирования {error.encoding}, смещение в байтах {error.start}.')
        # The prefix before a broken sequence can still anchor the editor in UTF-16 units.
        prefix = error.object[:error.start].decode(error.encoding, errors='replace')
        prefix = prefix.removeprefix('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
        line = prefix.rsplit('\n', 1)[-1]
        issue.update(line=prefix.count('\n') + 1, column=len(line.encode('utf-16-le')) // 2 + 1)
    elif getattr(error, 'status', None) == 413:
        issue.update(reason='INPUT_TOO_LARGE', message='Файл превышает лимит размера.')
    elif isinstance(error, ValueError):
        issue.update(reason='INVALID_INPUT', message='Недопустимый путь, размер или формат файла.')
    else:
        issue.update(reason='READ_FAILED', message='Не удалось безопасно прочитать файл.')
    return issue


def _translate(item, hashes, providers):
    """Accept only stream-owned paths, non-empty machine codes and positive coordinates."""
    if not isinstance(item, dict):
        raise ValueError('Invalid native issue')
    path, provider = item.get('path'), item.get('provider')
    count, code = item.get('count'), item.get('code')
    if (not isinstance(path, str) or path not in hashes or not isinstance(provider, str)
            or provider not in providers or type(count) is not int or count <= 0
            or not isinstance(code, str) or not re.fullmatch('[A-Z][A-Z0-9_]{0,63}', code)):
        raise ValueError('Invalid native issue identity')
    issue = {'path': path, 'provider': provider, 'count': count, 'code': code,
             'nodeId': 'ct-error:' + sha256(path.encode()).hexdigest(),
             'message': f'Code Tree не завершил анализ файла ({code}).'}
    if 'reason' in item:
        if not valid_issue_code(item['reason']):
            raise ValueError('Invalid native issue reason')
        issue.update(reason=item['reason'], message=f"Code Tree не завершил анализ файла ({item['reason']}).")
    for key in ('line', 'column'):
        if key in item:
            if type(item[key]) is not int or item[key] <= 0:
                raise ValueError('Invalid native issue position')
            issue[key] = item[key]
    return issue


def merge_native_errors(report, providers, hashes, diagnostics):
    """Validate aggregate and bounded per-file counts before publishing diagnostic nodes."""
    errors = diagnostics['nativeErrorCount']
    if report is None:
        if errors:
            diagnostics.update(analysisStatus='partial', failedFileCount=None,
                               processedFileCount=None, nativeDetails='unavailable')
        return
    if not isinstance(report, dict):
        raise ValueError('Invalid native diagnostics')
    failed, items = report.get('failedFileCount'), report.get('issues')
    if (type(report.get('errorCount')) is not int or report['errorCount'] != errors
            or type(failed) is not int or not 0 <= failed <= min(len(hashes), errors)
            or not isinstance(items, list) or len(items) > MAX_ISSUES or len(items) > failed
            or report.get('truncated') is not (len(items) < failed)):
        raise ValueError('Invalid native file counts')
    events, files = Counter(), Counter()
    issues = []
    seen = set()
    for item in items:
        issue = _translate(item, hashes, providers)
        name = issue['provider']
        files[name] += 1
        events[name] += issue['count']
        if (issue['path'] in seen or files[name] > providers[name]['files']
                or events[name] > providers[name]['errors']):
            raise ValueError('Inconsistent native issues')
        seen.add(issue['path'])
        issues.append(issue)
    remaining = errors - sum(events.values())
    if (len(items) == failed and remaining) or remaining < failed - len(items):
        raise ValueError('Inconsistent native event count')
    if errors:
        diagnostics.update(analysisStatus='partial', nativeDetails='truncated' if report['truncated'] else 'complete')
    diagnostics['failedFileCount'] += failed
    diagnostics['processedFileCount'] -= failed
    available = MAX_ISSUES - len(diagnostics['issues'])
    diagnostics['issues'].extend(issues[:max(available, 0)])
    if failed > min(len(issues), available):
        diagnostics['truncated'] = True
