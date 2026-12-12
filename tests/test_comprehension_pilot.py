"""Keep task order, source eligibility and time limits explicit in pilot data."""

from collections import Counter
import json

import pytest

from scripts.comprehension_pilot.recording import dry_run, mark, summarize, tasks_for


@pytest.fixture
def pilot_directory(tmp_path):
    """Seed moderator assignments without starting Atlas or collecting human observations."""
    run = {'taskLimitSeconds': 90,
           'participants': {f'P{person:02}': list(tasks_for(person)) for person in range(1, 9)}}
    (tmp_path / 'pilot.json').write_text(json.dumps(run), encoding='utf-8')
    return tmp_path


def test_assignments_balance_first_fixture_and_mode():
    """Every complete block of four people sees both datasets and both orders."""
    starts = Counter()
    for person in range(1, 13):
        tasks = list(tasks_for(person))
        for condition in ('dialog', 'panel'):
            assigned = [task for task in tasks if task['variant'] == condition]
            assert len({task['fixture'] for task in assigned}) == 1
            assert {task['category'] for task in assigned} == {'call', 'kafka', 'unknown'}
        starts[tasks[0]['fixture'], tasks[0]['variant']] += 1
    assert list(starts.values()) == [3, 3, 3, 3]


def test_recording_requires_checkpoints_before_correct_and_caps_timeout(pilot_directory):
    """Prevent premature correct scores and count an abandoned source milestone."""
    with pytest.raises(ValueError, match='previous assigned'):
        mark(pilot_directory, 'P01', 'X-kafka', 'start', instant=100)
    mark(pilot_directory, 'P01', 'X-call', 'start', instant=100)
    with pytest.raises(ValueError, match='graph stage'):
        mark(pilot_directory, 'P01', 'X-call', 'source', instant=101)
    mark(pilot_directory, 'P01', 'X-call', 'graph', instant=102)
    with pytest.raises(ValueError, match='required evidence'):
        mark(pilot_directory, 'P01', 'X-call', 'correct', instant=103)
    receipt = mark(pilot_directory, 'P01', 'X-call', 'timeout', instant=199)
    assert receipt['seconds'] == 90
    report = summarize(pilot_directory)
    assert report['outcomes']['dialog/call'] == {'timeout': 1, 'unstarted': 7}
    assert report['pairedCappedSourceTimes']['call']['conditions']['dialog'] == {'eligible': 1, 'missed': 1}
    assert report['pairedCappedSourceTimes']['call']['medianPanelMinusDialogSeconds'] is None


def test_simulation_keeps_unknown_out_of_source_comparison(pilot_directory):
    """Keep the missing source in the comparison and isolate the simulated database."""
    result = dry_run(pilot_directory, pilot_directory / 'dry.sqlite3')
    source_times = result['pairedCappedSourceTimes']
    assert set(source_times) == {'call', 'kafka'}
    assert source_times['kafka']['conditions']['panel'] == {'eligible': 1, 'missed': 1}
    assert source_times['kafka']['medianPanelMinusDialogSeconds'] == 88
    assert result['pairedCappedAnswerTimes']['unknown']['medianPanelMinusDialogSeconds'] == -86
    assert not (pilot_directory / 'events.sqlite3').exists()
