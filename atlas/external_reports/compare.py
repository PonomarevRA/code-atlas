"""Conservative matching and evidence requirements for an analyzer baseline."""

from collections import Counter, defaultdict, deque
from collections.abc import Iterable

from .limits import MAX_RECORDS, ReportError, identifier, mapping, text


def _membership(coverage: dict, field: str) -> set:
    """
    Read an explicit coverage array once for constant-time membership checks.
    """
    values = coverage.get(field, [])
    if not isinstance(values, list) or len(values) > MAX_RECORDS:
        raise ReportError("Invalid coverage array")
    return {identifier(value) if field == 'rules' else text(value) for value in values}


def _identity(item: dict) -> tuple:
    """
    Match within a single producer and rule, excluding coordinates that change on edits.

    A full provider fingerprint can survive a move. A partial one such as a line
    hash only refines the file, message, qualified symbol and source context.
    """
    scope = item['tool'], item['ruleId']
    if item['fingerprints']:
        return (*scope, 'fingerprints', tuple(sorted(item['fingerprints'].items())))
    context = item['file'], item['message'], item.get('symbolId', ''), item.get('contextHash', '')
    if item['partialFingerprints']:
        return (*scope, 'partialFingerprints', *context, tuple(sorted(item['partialFingerprints'].items())))
    return (*scope, 'context', *context)


def _suppressed(item: dict) -> bool:
    """
    Rejected or pending suppression requests do not silence a finding.
    """
    return any(s['status'] in ('', 'accepted') for s in item['suppressions'])


class _Index:
    """Group occurrences by identity without reducing duplicates to one diagnostic."""

    def __init__(self, report: dict):
        """
        Build the occurrence index and read optional trusted coverage outside SARIF.
        """
        if report.get('format') != 'sarif':
            raise ReportError("Only normalized SARIF reports are comparable")
        self.groups = defaultdict(list)
        for finding in report['findings']:
            self.groups[_identity(finding)].append(finding)
        self.runs = defaultdict(list)
        self.disabled = set()
        self.excluded = set()
        for run in report['metadata']['runs']:
            self.runs[run['tool']].append(run)
            for rule_id in run.get('disabledRules', []):
                self.excluded.add((run['tool'], rule_id))
            for rule in run['rules']:
                if not rule['enabled'] or rule['level'] == 'none':
                    self.disabled.add((run['tool'], rule['id']))
        coverage = mapping(report.get('coverage', {}))
        self.files = _membership(coverage, 'files')
        self.rules = _membership(coverage, 'rules')
        self.profile = text(coverage.get('profile'))
        self.complete = coverage.get('complete') is True and bool(self.profile.strip())

    def missing_evidence(self, item: dict) -> str:
        """
        Explain why an absent diagnostic cannot prove a repair on this side.
        """
        tool, rule = item['tool'], item['ruleId']
        if len(self.runs[tool]) != 1:
            return 'missing-or-ambiguous-run'
        if self.runs[tool][0]['successful'] is False:
            return 'failed-run'
        if not self.complete:
            return 'unconfirmed-coverage'
        if not item['file'] or item['file'] not in self.files:
            return 'file-not-covered'
        if rule not in self.rules or (tool, rule) in self.disabled:
            return 'rule-not-covered'
        return ''


def _absent_reason(item: dict, before: _Index, after: _Index) -> str:
    """
    Compare both coverage attestations and reject changed producer configurations.
    """
    missing = before.missing_evidence(item) or after.missing_evidence(item)
    if missing:
        return missing
    if before.profile != after.profile:
        return 'changed-profile'
    tool = item['tool']
    previous, current = before.runs[tool][0], after.runs[tool][0]
    for field in ('version', 'converter', 'converterVersion', 'automationId', 'settingsDigest'):
        if previous.get(field) != current.get(field):
            return 'changed-tool-or-settings'
    # Equal settings do not prove coverage if the converter or analyzer
    # explicitly excluded the rule in both reports.
    key = tool, item['ruleId']
    if key in before.excluded or key in after.excluded:
        return 'rule-not-covered'
    return ''


def _record(status: str, reason: str, before: dict | None = None, after: dict | None = None) -> dict:
    """
    Link evidence by opaque occurrence IDs. Do not export messages or file content.
    """
    return {'status': status, 'reason': reason,
            'beforeId': before['id'] if before else '', 'afterId': after['id'] if after else ''}


def _comparable(item: dict, previous: _Index, current: _Index) -> bool:
    """
    Require a single producer run on each side and evidence beyond an empty location.

    The caller has already grouped both occurrences by the same identity key.
    """
    tool = item['tool']
    if len(previous.runs[tool]) != 1 or len(current.runs[tool]) != 1:
        return False
    return bool(item['fingerprints'] or (item['file'] and item['message']))


def _history_keys(history: Iterable[dict], current: _Index) -> set:
    """
    Retain only unique historical identities present in the current report.
    """
    keys = set()
    for report in history:
        previous = _Index(report)
        for key, group in previous.groups.items():
            if len(group) != 1 or len(current.groups.get(key, ())) != 1:
                continue
            if _comparable(group[0], previous, current) and not _suppressed(group[0]):
                keys.add(key)
        del previous, report
    return keys


def _occurrences(old: list, new: list) -> list:
    """
    Pair equal identities only if unique or the exact multisets of locations agree.

    A shifted duplicate cannot be uniquely identified without further evidence.
    """
    if len(old) == len(new) == 1:
        return [(old[0], new[0])]
    if len(old) != len(new):
        return []
    # Prefer the same suppression state at a shared location, including when the
    # producer reorders duplicates. FIFO preserves occurrence IDs on a self-diff.
    locations = defaultdict(deque)
    for item in old:
        point = item['file'], item['line'], item['column']
        locations[point, _suppressed(item)].append(item)
    pairs = []
    for item in new:
        point = item['file'], item['line'], item['column']
        suppressed = _suppressed(item)
        candidates = locations[point, suppressed] or locations[point, not suppressed]
        if not candidates:
            return []
        pairs.append((candidates.popleft(), item))
    return pairs


def compare_reports(before: dict, after: dict, *, history: Iterable[dict] = ()) -> dict:
    """
    Compare two normalized SARIF reports without declaring unconfirmed fixes.

    Args:
        before: Baseline, optionally extended with explicit coverage evidence.
        after: Current report with the same optional coverage contract.
        history: Earlier normalized reports identifying returned diagnostics.
    Returns:
        Counts by status, newCount including returns, and per-occurrence reasons.
        A repair requires both manifests to confirm complete=true, profile, files
        and rules. Neither a SARIF rule table nor a successful process proves scope.
    Raises:
        ReportError: A graph or invalid coverage document was given.
    """
    previous, current = _Index(before), _Index(after)
    historic = _history_keys(history, current)
    items, removed, added = [], [], []
    conflicts = set()
    for key in dict.fromkeys([*previous.groups, *current.groups]):
        old, new = previous.groups.get(key, []), current.groups.get(key, [])
        if not old:
            added.extend(new)
            continue
        if not new:
            removed.extend(old)
            continue
        pairs = _occurrences(old, new) if _comparable(old[0], previous, current) else []
        if not pairs:
            conflicts.add(key[:2])
            items.extend(_record('incomparable', 'identity-conflict', before=x) for x in old)
            items.extend(_record('incomparable', 'identity-conflict', after=x) for x in new)
            continue
        for baseline, latest in pairs:
            if _suppressed(latest):
                items.append(_record('suppressed', 'analyzer-suppression', baseline, latest))
            elif _suppressed(baseline):
                items.append(_record('returned', 'suppression-removed', baseline, latest))
            else:
                items.append(_record('known', key[2], baseline, latest))

    # A changed fingerprint, message or unmappable path may describe the old
    # diagnostic. Treat simultaneous loss and gain under one rule conservatively.
    removed_rules = {(item['tool'], item['ruleId']) for item in removed}
    added_rules = {(item['tool'], item['ruleId']) for item in added}
    conflicts.update(removed_rules & added_rules)
    for item in removed:
        reason = _absent_reason(item, previous, current)
        if (item['tool'], item['ruleId']) in conflicts or len(previous.groups[_identity(item)]) > 1:
            reason = 'identity-conflict'
        elif _suppressed(item):
            reason = 'previously-suppressed'
        items.append(_record('incomparable' if reason else 'fixed', reason or 'covered-absence', before=item))
    for item in added:
        if _suppressed(item):
            status, reason = 'suppressed', 'analyzer-suppression'
        elif (item['tool'], item['ruleId']) in conflicts:
            status, reason = 'incomparable', 'identity-conflict'
        elif _identity(item) in historic:
            status, reason = 'returned', 'historical-match'
        else:
            status, reason = 'new', 'baseline-absence'
        items.append(_record(status, reason, after=item))

    totals = Counter(item['status'] for item in items)
    names = ('new', 'known', 'fixed', 'returned', 'suppressed', 'incomparable')
    return {'counts': {name: totals[name] for name in names},
            'newCount': totals['new'] + totals['returned'], 'items': items}
