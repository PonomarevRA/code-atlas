"""Проверки UI после обновления входят в обычный pytest без дополнительного test stack."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from atlas import desktop_window


BASE_URL = 'http://127.0.0.1:8765'


class Handlers(list):
    """Модель подписок на загрузку документа и изменение состояния pywebview."""

    def __iadd__(self, callback):
        """Подключает обработчик без запуска GUI."""
        self.append(callback)
        return self

    def __isub__(self, callback):
        """Проверяет, что подписка освобождена ровно один раз."""
        self.remove(callback)
        return self


class PickerWindow:
    """Native fixture фиксирует только UI-вызовы; выбранные папки не читаются."""

    def __init__(self, answers, current_url=BASE_URL + '/?repo=one&node=method'):
        """Задаёт ответы picker и текущую карту без взаимодействия с macOS."""
        self.answers = list(answers)
        self.current_url = current_url
        self.picks = []
        self.loads = []
        self.errors = []
        self.events = SimpleNamespace(loaded=Handlers(), shown=Handlers(), closing=Handlers())
        self.state = Handlers()
        self.scripts = []

    def create_file_dialog(self, kind, **options):
        """Выдаёт управляемый выбор, отмену, ошибку или повторный вход в action."""
        self.picks.append((kind, options))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer() if callable(answer) else answer

    def get_current_url(self):
        return self.current_url

    def load_url(self, url):
        self.loads.append(url)

    def run_js(self, script):
        """Сохраняет фактическое сообщение для проверки адресата и экранирования."""
        self.scripts.append(script)

    def create_confirmation_dialog(self, title, message):
        self.errors.append((title, message))


def picker(window):
    """Имитирует загрузку документа с реальными подписками приложения."""
    webview = SimpleNamespace(FileDialog=SimpleNamespace(FOLDER='folder-mode'))
    binding = desktop_window.ProjectFolderPicker(window, webview, BASE_URL)
    window.events.loaded[0]()
    return binding


@pytest.mark.parametrize('filename,expected', [
    ('test_ui_post_update.mjs', 'Post-update fitted zoom, read/export deadline recovery and search history PASS'),
    ('test_project_folder.mjs', 'Project folder drafts, delayed selection, cancellation, source mode and Excel submission PASS'),
])
def test_post_update_ui_contracts(filename, expected):
    """Проверяет форму проекта, масштаб, повтор загрузки и восстановление поиска после Back."""
    node = shutil.which('node')
    if node is None:
        pytest.skip('Для проверки frontend нужен Node.js')
    script = Path(__file__).with_name(filename)
    result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert expected in result.stdout


@pytest.mark.parametrize('answer', [None, (), []])
def test_folder_picker_cancel_is_noop(answer):
    """Отмена не перезагружает карту и не заменяет её выбранным путём."""
    window = PickerWindow([answer])
    picker(window).select()
    assert window.loads == [] and window.errors == []
    assert window.picks == [('folder-mode', {'directory': '', 'allow_multiple': False})]
    assert 'atlas-folder-result' in window.scripts[-1] and 'detail: null' in window.scripts[-1]


@pytest.mark.parametrize('current', [
    None, 'https://example.com/?repo=other', 'http://127.0.0.1:8766/', 'javascript:alert(1)',
    BASE_URL + '/wiki.html', 'http://user@127.0.0.1:8765/',
])
def test_folder_picker_requires_owned_map(current):
    """Посторонняя страница не получает диалог и путь даже при запросе через меню."""
    window = PickerWindow([('/tmp/a-selected-project',)], current_url=current)
    picker(window).select()
    assert not (window.loads or window.scripts or window.picks)


def test_folder_picker_delivers_one_path_without_navigation():
    """Кнопка использует одноразовый запрос, а выбранная папка передаётся только в поле карты."""
    path = '/tmp/Папка "один" \\ test'
    window = PickerWindow([(path,)])
    binding = picker(window)
    ticket = binding.ticket
    notify = window.state[0]
    notify('delete', 'atlasProjectFolder', ticket)
    notify('change', 'other', ticket)
    notify('change', 'atlasProjectFolder', 'stale')
    assert not window.picks
    notify('change', 'atlasProjectFolder', ticket)
    notify('change', 'atlasProjectFolder', ticket)
    assert window.picks == [('folder-mode', {'directory': '', 'allow_multiple': False})]
    assert not window.errors and not window.loads
    assert 'atlas-folder-open' in window.scripts[-2]
    result = window.scripts[-1]
    assert 'atlas-folder-result' in result and json.dumps(path) in result
    assert ticket in result and binding.ticket != ticket
    assert 'location.origin' in result and BASE_URL in result and 'window.top' in result
    binding.close()
    assert not window.state and not window.events.loaded


@pytest.mark.parametrize('change', ['foreign', 'reload', 'close'])
def test_folder_picker_navigation_drops_pending_delivery(change):
    """Запоздалый результат нельзя передавать следующему документу, даже на том же origin."""
    window = PickerWindow([])
    binding = picker(window)

    def navigate():
        """Меняет получателя до ответа системного диалога."""
        if change == 'foreign':
            window.current_url = 'https://example.com/'
        elif change == 'reload':
            window.events.loaded[0]()
        else:
            binding.close()
        return ('/tmp/secret',)

    window.answers = [navigate]
    binding.select()
    assert not window.loads and not window.errors
    assert not any('/tmp/secret' in script for script in window.scripts)


def test_folder_picker_reentry_does_not_open_another_dialog():
    """Повторный вызов во время picker пропускается, следующий самостоятельный выбор разрешён."""
    window = PickerWindow([])
    action = picker(window).select

    def nested_choice():
        """Моделирует второй menu callback, пока первый picker ещё открыт."""
        action()
        return ('/tmp/selected',)

    window.answers = [nested_choice, None]
    action()
    assert len(window.picks) == 1 and not window.loads
    action()
    assert len(window.picks) == 2 and not window.loads


@pytest.mark.parametrize('failure_stage', ['picker', 'delivery', 'error-dialog'])
def test_folder_picker_error_reports_and_releases_lock(failure_stage, monkeypatch, caplog):
    """Ошибка UI остаётся видимой в логе и не блокирует повторную команду меню."""
    window = PickerWindow([RuntimeError('picker unavailable'), None])

    def fail(*args, **kwargs):
        """Моделирует отказ native UI без доступа к файловой системе."""
        raise RuntimeError('native UI unavailable')

    action = picker(window).select
    if failure_stage == 'delivery':
        window.answers[0] = ('/tmp/selected',)
        original = window.run_js
        monkeypatch.setattr(window, 'run_js', lambda script: fail() if '/tmp/selected' in script else original(script))
    elif failure_stage == 'error-dialog':
        monkeypatch.setattr(window, 'create_confirmation_dialog', fail)
    action()
    assert 'Native project folder selection failed' in caplog.text
    if failure_stage == 'error-dialog':
        assert 'Native error dialog unavailable' in caplog.text
    else:
        assert len(window.errors) == 1
    action()
    assert len(window.picks) == 2, 'the error must release the nonblocking picker lock'


@pytest.mark.parametrize('platform,has_picker', [('darwin', True), ('win32', False), ('linux', False)])
def test_folder_picker_menu_is_macos_only(platform, has_picker, monkeypatch, tmp_path):
    """Команда разрешения папки не добавляется в меню платформ с другим механизмом доступа."""
    menu_type = lambda title, items: SimpleNamespace(title=title, items=items)
    action_type = lambda title, function: SimpleNamespace(title=title, function=function)
    monkeypatch.setitem(sys.modules, 'webview.menu', SimpleNamespace(Menu=menu_type, MenuAction=action_type, MenuSeparator=object))
    monkeypatch.setattr(sys, 'platform', platform)
    window = PickerWindow([None])
    window.destroy = lambda: None
    window.run_js = lambda script: False
    native = {}
    from atlas import native_menu, native_toolbar
    monkeypatch.setattr(native_menu, 'install_native_menu', lambda *args, **kwargs: native.update(kwargs))
    monkeypatch.setattr(native_toolbar, 'install_native_toolbar', lambda *args, **kwargs: None)
    started = {}
    webview = SimpleNamespace(settings={}, create_window=lambda *args, **kwargs: window,
                              start=lambda **kwargs: started.update(kwargs), FileDialog=SimpleNamespace(FOLDER='folder-mode'))
    desktop_window.show_window(webview, BASE_URL, tmp_path)
    if platform == 'darwin':
        for loaded in window.events.loaded:
            loaded()
        assert started['menu'] == []
        titles = [title for title, callback in native['file_actions']]
        assert 'Choose Project Folder…' in titles
    else:
        titles = [getattr(item, 'title', '') for item in started['menu'][0].items]
        assert 'Выбрать папку проекта для чтения…' not in titles
