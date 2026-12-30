"""Check Code Tree inputs at the boundary of the isolated checkout copy."""

import os
from pathlib import Path
import stat

import pytest

from atlas import code_tree_formats as formats, sandbox_launcher as launcher


def _write_inputs(root: Path, names):
    """Give each input distinct bytes so a misplaced copy is detectable."""
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())


@pytest.mark.parametrize('names', [
    ('Proof.lean', 'paper/main.tex', 'paper/references.bib'),
    ('Proof.agda', 'Book.typ', 'kernel.METAL', 'alu.sv', 'grammar.g4', 'view.jinja2'),
    ('trace.jit.txt', 'config/tsconfig.spec.json', 'src/CMakeLists.txt', 'compile_commands.json'),
    ('api.abi.json', 'contract.evm.hex', 'sdkconfig.defaults.esp32', 'templates/NOTES.txt'),
    ('package.json', 'pyproject.toml', 'go.mod', 'pom.xml', 'Cargo.toml', 'tsconfig.json'),
], ids=['science', 'other-sources', 'special-names', 'compound', 'atlas-manifests'])
def test_stage_preserves_read_only_inputs(tmp_path, names):
    """Projects containing only one family of inputs must also stage successfully."""
    root, copy = tmp_path / 'repo', tmp_path / 'copy'
    _write_inputs(root, names)
    assert launcher.stage(root, copy) == len(names)
    for name in names:
        staged = copy / name
        assert staged.read_bytes() == name.encode()
        assert not staged.samefile(root / name)
        if os.name == 'posix':
            assert stat.S_IMODE(staged.stat().st_mode) == 0o444


def test_stage_matches_code_tree_inventory(tmp_path):
    """Catch drift when Code Tree adds a suffix or a special project filename."""
    root, copy = tmp_path / 'repo', tmp_path / 'copy'
    expected = {f'example.{suffix}' for suffix in formats._SUFFIXES}
    expected.update(formats._NAMES)
    expected.update({'example.jit.txt', 'tsconfig.build.json'})
    for name in expected:
        assert formats.is_source(Path(name)) or formats.project_frame(name), name
    _write_inputs(root, expected | {'other.txt', 'other.json'})
    launcher.stage(root, copy)
    assert {path.name for path in copy.iterdir()} == expected


def test_stage_checks_content_for_ambiguous_names(tmp_path):
    """Distinguish Blender, shell and AsciiDoc inputs from unrelated data and keys."""
    root, copy = tmp_path / 'repo', tmp_path / 'copy'
    root.mkdir()
    valid = {
        'scene.blend': b'BLENDER-v300\x00\xff',
        'setup.in': b'#!/bin/sh\necho ok',
        'install.in': b'#!/bin/ash\necho ok',
        'configure.in': b'#!/bin/bash\necho ok',
        'plain.sh.in': b'echo ok',
        'plain.bash.in': b'echo ok',
        'intro.asc': b'= Introduction',
    }
    invalid = {
        'notes.blend': b'notes about BLENDER-v300',
        'values.in': b'PLACEHOLDER=@VALUE@',
        'script.in': b'#!/usr/bin/python3\nprint(1)',
        'secrets.asc': b'-----BEGIN PGP PRIVATE KEY BLOCK-----\n',
        'backup.ASC': 'preamble\n-----BEGIN PGP PRIVATE KEY BLOCK-----\n'.encode('utf-16'),
    }
    for name, data in (valid | invalid).items():
        (root / name).write_bytes(data)
    assert launcher.stage(root, copy) == len(valid)
    assert {file.name: file.read_bytes() for file in copy.iterdir()} == valid


def test_stage_rejects_lookalikes_and_unsafe_paths(tmp_path):
    """A recognized suffix must not allow links, hidden files or skipped trees."""
    root, copy = tmp_path / 'repo', tmp_path / 'copy'
    _write_inputs(root, [
        'main.py', 'notes.txt', 'secrets.json', 'trace.jit.txt.bak', 'other.jitx.txt',
        'mytsconfig.json', 'docs/NOTES.txt', 'sdkconfig.defaults.key', '.env',
        '.private.bib', '.cache/paper.tex', 'node_modules/lib.lean',
        'Vendor/book.typ', 'dist/build.jit.txt', 'obj/tsconfig.generated.json',
    ])
    if os.name == 'posix':
        outside = tmp_path / 'outside'
        _write_inputs(outside, ['secret.lean'])
        (root / 'link.tex').symlink_to(outside / 'secret.lean')
        (root / 'linked').symlink_to(outside, target_is_directory=True)
        os.link(outside / 'secret.lean', root / 'alias.bib')
    assert launcher.stage(root, copy) == 1
    assert list(copy.iterdir()) == [copy / 'main.py']


def test_stage_counts_rejected_probes_against_read_budget(tmp_path, monkeypatch):
    """Discarding ambiguous input after inspection cannot refund bytes already read."""
    root = tmp_path / 'repo'
    root.mkdir()
    (root / 'unknown.in').write_bytes(b'abc')
    (root / 'unknown.blend').write_bytes(b'xyz')
    monkeypatch.setattr(launcher, 'MAX_BYTES', 5)
    with pytest.raises(ValueError, match='budget'):
        launcher.stage(root, tmp_path / 'copy')


@pytest.mark.parametrize(('limit', 'value', 'message'), [
    ('MAX_FILE', 2, 'budget'),
    ('MAX_BYTES', 5, 'budget'),
    ('MAX_FILES', 1, 'budget'),
    ('MAX_ENTRIES', 1, 'Too many entries'),
])
def test_stage_enforces_limits_on_science_files(tmp_path, monkeypatch, limit, value, message):
    """Two equal-sized files make both byte limits independent of traversal order."""
    root = tmp_path / 'repo'
    root.mkdir()
    for name in ('proof.lean', 'paper.tex'):
        (root / name).write_bytes(b'abc')
    monkeypatch.setattr(launcher, limit, value)
    with pytest.raises(ValueError, match=message):
        launcher.stage(root, tmp_path / 'copy')
