"""Проверки эквивалентности при одном вычислении префикса на каталог."""
from hashlib import sha256
from pathlib import Path

import pytest

from atlas import architecture_facts, project_file_inventory


def test_git_inventory_filters_normalizes_and_limits(tmp_path, monkeypatch):
    """Фильтрация и нормализация предшествуют сортировке и лимиту уникальных путей."""
    data = (b'z.py\0src/./a.py\0src//a.py\0./root.py\0doc/file.md\0'
            b'../bad\0/root\0a/../x\0a/.git/x\0src/obj/out\0a:b\0a\\b\0cut')
    monkeypatch.setattr(project_file_inventory, '_git_files', lambda _: (data, True))
    monkeypatch.setattr(project_file_inventory, 'MAX_FILES', 3)
    result = project_file_inventory.project_file_inventory(tmp_path)
    assert result['files'] == ['doc/file.md', 'root.py', 'src/a.py']
    assert result['truncated'] is True
    expected = b'doc/file.md\0root.py\0src/a.py\0git-files:True'
    assert result['fingerprint'] == sha256(expected).hexdigest()


def test_directory_inventory_preserves_relative_paths(tmp_path, monkeypatch):
    """Базовая директория не добавляет ./, вложенные пути остаются POSIX."""
    for name in ('root.py', 'a/z.py', 'a/б/у.py', '.cache/hidden.py', 'src/bin/hidden.py'):
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    monkeypatch.setattr(project_file_inventory, '_git_files', lambda _: None)
    monkeypatch.chdir(tmp_path)
    result = project_file_inventory.project_file_inventory(Path('.'))
    assert result['files'] == ['a/z.py', 'a/б/у.py', 'root.py']
    assert result['truncated'] is False
    excluded = ['a/б', 'src/bin/hidden.py', '.cache']
    files, reasons = architecture_facts.inventory(Path('.'), excluded)
    assert files == ['a/z.py', 'root.py']
    assert not reasons
    monkeypatch.setattr(architecture_facts, 'MAX_FILES', 1)
    assert architecture_facts.inventory(tmp_path, excluded) == (['root.py'], ['inventory-limit'])


def test_inventory_does_not_descend_into_link(tmp_path, monkeypatch):
    """Архитектурный проход отмечает только ссылки, попадающие в область проверки."""
    root = tmp_path / 'project'
    root.mkdir()
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'foreign.py').touch()
    try:
        (root / 'alias').symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip('Creating directory symlinks requires permission on this platform')
    monkeypatch.setattr(project_file_inventory, '_git_files', lambda _: None)
    assert project_file_inventory.project_file_inventory(root)['files'] == []
    assert architecture_facts.inventory(root) == ([], ['inventory-symlink'])
    assert architecture_facts.inventory(root, ['alias']) == ([], [])
