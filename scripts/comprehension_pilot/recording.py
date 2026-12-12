"""Counterbalance participant cards and record moderator judgments locally."""

from collections import defaultdict
from contextlib import closing, contextmanager
import json
import sqlite3
from statistics import median
import time
from urllib.parse import urlencode

from .fixtures import BASELINE, CATEGORIES


ORDERS = (
    (('X', 'dialog'), ('Y', 'panel')),
    (('Y', 'panel'), ('X', 'dialog')),
    (('X', 'panel'), ('Y', 'dialog')),
    (('Y', 'dialog'), ('X', 'panel')),
)
OUTCOMES = ('correct', 'incorrect', 'timeout')
MARKS = ('start', 'graph', 'source', 'wrong-branch', 'wrong-revision', *OUTCOMES)
SCHEMA = """CREATE TABLE IF NOT EXISTS events (
    participant TEXT NOT NULL, task TEXT NOT NULL, kind TEXT NOT NULL, instant REAL NOT NULL
)"""


def tasks_for(person):
    """Return two matched sets in balanced order, with one UI mode per set."""
    for fixture, variant in ORDERS[(person - 1) % len(ORDERS)]:
        for category in CATEGORIES:
            yield {'id': f'{fixture}-{category}', 'fixture': fixture, 'category': category,
                   'variant': variant}


def write_run(directory, fixtures, port, count, seconds):
    """Put participant prompts, reference answers and scoring configuration in separate files."""
    cards = directory / 'cards'
    cards.mkdir()
    participants = {}
    for person in range(1, count + 1):
        identifier = f'P{person:02}'
        participants[identifier] = list(tasks_for(person))
        text = [f'# Участник {identifier}',
                'Откройте ссылку по сигналу модератора. Обоснуйте ответ по схеме и исходнику, '
                'если исходник доступен. Скажите модератору, когда найдёте связь и проверенную строку.']
        for task in participants[identifier]:
            fixture = fixtures[task['fixture']]
            query = urlencode({'repo': fixture['projectId'], 'view': 'architecture', 'scale': 'projects',
                               'sourceView': task['variant']})
            url = f'http://127.0.0.1:{port}/?{query}'
            text.extend([f"## {task['id']}", fixture['prompts'][task['category']], f'[Открыть Atlas]({url})'])
        (cards / f'{identifier}.md').write_text('\n\n'.join(text) + '\n', encoding='utf-8')
    rubric = {}
    for name, fixture in fixtures.items():
        rubric[name] = {key: value for key, value in fixture.items() if key != 'prompts'}
    write_json(directory / 'moderator-rubric.json', rubric)
    write_json(directory / 'pilot.json', {'schemaVersion': 1, 'baseline': BASELINE,
                                        'taskLimitSeconds': seconds, 'participants': participants})


def write_json(path, value):
    """Publish a new receipt atomically after every required field is prepared."""
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def load_run(directory):
    """Use the assignment and time cap written by preparation."""
    return json.loads((directory / 'pilot.json').read_text(encoding='utf-8'))


@contextmanager
def session(database):
    """Open the local event log with schema initialized under SQLite's own lock."""
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(SCHEMA)
        yield connection


def mark(directory, person, task_id, mark_kind, *, instant=None, database=None):
    """Record one stage or final judgment and return elapsed seconds, capped at deadline."""
    run = load_run(directory)
    assignments = run['participants'].get(person, [])
    task = next((item for item in assignments if item['id'] == task_id), None)
    if not task:
        raise ValueError('Unknown participant/task assignment')
    if mark_kind not in MARKS:
        raise ValueError('Unknown event')
    if mark_kind == 'source' and task['category'] == 'unknown':
        raise ValueError('Unknown tasks have no required proof line; score the explanation instead')
    now = time.monotonic() if instant is None else instant
    limit = run['taskLimitSeconds']
    with session(database or directory / 'events.sqlite3') as connection:
        connection.execute('BEGIN IMMEDIATE')
        previous = list(connection.execute(
            'SELECT kind, instant FROM events WHERE participant=? AND task=? ORDER BY rowid',
            (person, task_id),
        ))
        marks = dict(previous)
        elapsed = event_elapsed(marks, mark_kind, now, task['category'])
        if mark_kind == 'start':
            guard_active_task(connection, person, task_id, assignments)
        if elapsed > limit or mark_kind == 'timeout':
            mark_kind, now = 'timeout', marks.get('start', now) + limit
            elapsed = limit
        connection.execute('INSERT INTO events VALUES (?, ?, ?, ?)', (person, task_id, mark_kind, now))
    return {'participant': person, 'task': task_id, 'event': mark_kind,
            'seconds': round(min(elapsed, limit), 3)}


def event_elapsed(marks, kind, instant, category):
    """Enforce one final outcome and prevent out-of-order stage events."""
    if kind == 'start':
        if marks:
            raise ValueError('This attempt already exists')
        return 0
    if 'start' not in marks:
        raise ValueError('Start the attempt first')
    if any(outcome in marks for outcome in OUTCOMES):
        raise ValueError('This attempt already has an outcome')
    if kind in ('graph', 'source') and kind in marks:
        raise ValueError('This stage was already recorded')
    if kind == 'source' and 'graph' not in marks:
        raise ValueError('Record the graph stage before the verified source')
    if kind == 'correct' and ('graph' not in marks or category != 'unknown' and 'source' not in marks):
        raise ValueError('Record the required evidence stages before a correct judgment')
    if instant < max(marks.values()):
        raise ValueError('Monotonic clock moved backward; keep the recording in one boot')
    return instant - marks['start']


def guard_active_task(connection, person, task_id, assignments):
    """Keep the scheduled order and allow one active attempt per participant."""
    completed = {row[0] for row in connection.execute(
        "SELECT task FROM events WHERE participant=? AND kind IN ('correct', 'incorrect', 'timeout')",
        (person,),
    )}
    if task_id != next(task['id'] for task in assignments if task['id'] not in completed):
        raise ValueError('Finish the previous assigned task first; use timeout if its deadline expired')


def attempts(directory, database=None):
    """Keep unstarted/pending attempts visible and cap unfinished time after the deadline."""
    run = load_run(directory)
    limit = run['taskLimitSeconds']
    with session(database or directory / 'events.sqlite3') as connection:
        events = defaultdict(list)
        for person, task, kind, instant in connection.execute(
            'SELECT participant, task, kind, instant FROM events ORDER BY rowid'
        ):
            events[(person, task)].append((kind, instant))
    for person, tasks in run['participants'].items():
        for task in tasks:
            previous = events[(person, task['id'])]
            marks = dict(previous)
            outcome = next((kind for kind in OUTCOMES if kind in marks), None)
            if not marks:
                outcome = 'unstarted'
            elif not outcome:
                outcome = 'timeout' if time.monotonic() - marks['start'] >= limit else 'pending'
            yield attempt_result(person, task, previous, marks, outcome, limit)


def attempt_result(person, task, events, marks, outcome, limit):
    """Report raw stage durations and a capped outcome suitable for a paired median."""
    row = {'participant': person, **task, 'outcome': outcome}
    if 'start' not in marks:
        return row
    start = marks['start']
    for stage in ('graph', 'source'):
        row[f'{stage}Seconds'] = round(marks[stage] - start, 3) if stage in marks else None
    row['wrongBranches'] = sum(kind == 'wrong-branch' for kind, _ in events)
    row['wrongRevisions'] = sum(kind == 'wrong-revision' for kind, _ in events)
    if outcome in OUTCOMES:
        row['answerSeconds'] = round(marks['correct'] - start, 3) if outcome == 'correct' else None
        row['cappedAnswerSeconds'] = limit if row['answerSeconds'] is None else row['answerSeconds']
    return row


def paired_times(completed, metric, limit):
    """Use the same cap when a completed attempt never reached this milestone."""
    pairs = defaultdict(dict)
    by_category = {}
    for row in completed:
        value, category, variant = row[metric], row['category'], row['variant']
        counts = by_category.setdefault(category, {arm: {'eligible': 0, 'missed': 0} for arm in ('dialog', 'panel')})
        counts[variant]['eligible'] += 1
        counts[variant]['missed'] += value is None
        pairs[(row['participant'], category)][variant] = limit if value is None else value
    differences = defaultdict(list)
    for (_, category), pair in pairs.items():
        if len(pair) == 2:
            differences[category].append(pair['panel'] - pair['dialog'])
    return {
        category: {'conditions': counts, 'pairs': len(differences[category]),
                   'medianPanelMinusDialogSeconds': round(median(differences[category]), 3)
                   if differences[category] else None}
        for category, counts in by_category.items()
    }


def summarize(directory, database=None):
    """Aggregate outcomes and paired milestone times by task, never pooling unlike cases."""
    rows = list(attempts(directory, database))
    limit = load_run(directory)['taskLimitSeconds']
    conditions = {}
    for row in rows:
        variant, category, outcome = row['variant'], row['category'], row['outcome']
        counts = conditions.setdefault(f'{variant}/{category}', {})
        counts[outcome] = counts.get(outcome, 0) + 1
    completed = [row for row in rows if 'cappedAnswerSeconds' in row]
    sourced = [row for row in completed if row['category'] != 'unknown']
    return {'outcomes': conditions,
            'pairedCappedGraphTimes': paired_times(completed, 'graphSeconds', limit),
            'pairedCappedSourceTimes': paired_times(sourced, 'sourceSeconds', limit),
            'pairedCappedAnswerTimes': paired_times(completed, 'answerSeconds', limit),
            'attempts': rows}


def dry_run(directory, database):
    """Exercise both arms, unknown, error and timeout using synthetic events only."""
    run = load_run(directory)
    start = time.monotonic()
    first_six = run['participants']['P01']
    for index, task in enumerate(first_six):
        task_id = task['id']
        actions = [('start', 0), ('graph', 1)]
        if task['category'] != 'unknown' and index != 4:
            actions.append(('source', 2))
        if index == 1:
            actions.append(('wrong-branch', 3))
        outcome = 'timeout' if index == 2 else 'incorrect' if index == 4 else 'correct'
        actions.append((outcome, 4))
        for kind, elapsed in actions:
            mark(directory, 'P01', task_id, kind, instant=start + index * 600 + elapsed,
                 database=database)
    result = summarize(directory, database)
    simulated = [row for row in result['attempts'] if row['participant'] == 'P01']
    if sorted(row['outcome'] for row in simulated) != ['correct'] * 4 + ['incorrect', 'timeout']:
        raise RuntimeError('Dry run did not record the expected outcomes')
    metrics = {key: value for key, value in result.items() if key != 'attempts'}
    return {'simulated': True, 'attempts': len(simulated), **metrics}
