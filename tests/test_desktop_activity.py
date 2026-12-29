"""Границы активности macOS на реальном worker без нативных окон в тестах."""

import sys
from threading import get_ident
from unittest.mock import Mock, call

import pytest

from atlas import store
from atlas.desktop_activity import user_initiated_activity
from atlas.search_activity import interactive_search
from test_jobs import fake_build


@pytest.fixture
def cocoa(monkeypatch):
    """Подменяет уже загруженный PyObjC, не требуя его установки на CI."""
    foundation = Mock()
    monkeypatch.setitem(sys.modules, 'Foundation', foundation)
    monkeypatch.setitem(sys.modules, 'AppKit', Mock())
    return foundation.NSProcessInfo.processInfo.return_value


@pytest.mark.parametrize('outcome', ['completed', 'failed', 'cancelled'])
def test_map_worker_activity_lifetime(tmp_path, source_project, monkeypatch, cocoa, outcome):
    """Активность охватывает сборку и запись, завершается до отправки производных работ."""
    state = store.ProjectStore(tmp_path / 'state')
    events = []
    threads = []
    token = object()

    def begin(options, reason):
        """Записывает фактический режим работы и поток, получивший токен."""
        threads.append(get_ident())
        events.append(('begin', options, reason))
        return token

    def extract(*args, **kwargs):
        """Запрашивает отмену в точке, после которой worker проверит флаг."""
        threads.append(get_ident())
        events.append('extract')
        if outcome == 'failed':
            raise ValueError('test build failure')
        if outcome == 'cancelled':
            state.cancel_retired_build()
        return fake_build(*args, **kwargs)

    def end(activity):
        """Проверяет момент возврата токена относительно очистки очереди."""
        threads.append(get_ident())
        events.append(('end', activity, state.active_job))

    cocoa.beginActivityWithOptions_reason_.side_effect = begin
    cocoa.endActivity_.side_effect = end
    monkeypatch.setattr(store, 'build_graph', extract)
    state.on_snapshot_published = lambda project, snapshot: events.append(('published', project, snapshot))

    try:
        job = state.add(str(source_project))['job']
    finally:
        state.executor.shutdown(wait=True)

    finished = state.get_job(job['id'])
    option = sys.modules['Foundation'].NSActivityUserInitiatedAllowingIdleSystemSleep
    expected = [('begin', option, 'Code Atlas map build'), 'extract', ('end', token, None)]
    if outcome == 'completed':
        assert finished['status'] == 'completed'
        assert not finished['followupsPending']
        expected.append(('published', job['projectId'], job['id']))
    else:
        assert finished['status'] == 'failed'
        if outcome == 'failed':
            assert finished['error'] == 'test build failure'
    assert events == expected
    assert len(set(threads)) == 1 and threads[0] != get_ident()


def test_overlapping_activities_release_their_own_tokens(cocoa):
    """Завершение поиска не снимает активность оставшейся сборки."""
    build, search = object(), object()
    cocoa.beginActivityWithOptions_reason_.side_effect = [build, search]
    with user_initiated_activity('Code Atlas map build'):
        with interactive_search():
            cocoa.endActivity_.assert_not_called()
        cocoa.endActivity_.assert_called_once_with(search)
    assert cocoa.endActivity_.call_args_list == [call(search), call(build)]


def test_bridge_errors_do_not_mask_work(cocoa):
    """Отказ PyObjC при входе и выходе не должен менять результат или ошибку операции."""
    cocoa.beginActivityWithOptions_reason_.side_effect = RuntimeError('unavailable')
    ran = []
    with user_initiated_activity('test'):
        ran.append('done')
    assert ran == ['done']
    cocoa.endActivity_.assert_not_called()

    cocoa.beginActivityWithOptions_reason_.side_effect = None
    cocoa.endActivity_.side_effect = RuntimeError('release failed')
    with pytest.raises(ValueError, match='worker failure'):
        with user_initiated_activity('test'):
            raise ValueError('worker failure')
    cocoa.endActivity_.assert_called_once()
