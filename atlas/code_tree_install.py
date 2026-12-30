"""Offline Code Tree maintenance commands. Only the explicit local CLI may install code."""

from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from .code_tree_adapter import CURRENT_INDEX, build_graph, check_installation, executable
from .code_tree_native import engine_digest, library_path
from .code_tree_provider import Engine, bind_engine, profile_directory, selected_engine
from .map_storage import checked_path
from .process_lock import ProcessLock


def _details(engine: Engine | None) -> dict:
    """Report the selected version and content identity without exposing host paths."""
    info = check_installation()
    with TemporaryDirectory() as directory:
        root = Path(directory)
        binary = executable(root)
        digest = engine_digest(binary, library_path(binary, root)).hex()
    source = 'managed' if engine else 'default'
    return dict(info, engineFingerprint=digest, source=source)


def _probe(engine: Engine | None) -> dict:
    """Check installation and rollback targets with both a new call and an incremental rebind."""
    with bind_engine(engine), TemporaryDirectory(prefix='atlas-ct-probe-') as work:
        info = _details(engine)
        if info['index'] != CURRENT_INDEX:
            raise ValueError(f'Atlas requires {CURRENT_INDEX}')
        root = Path(work) / 'src'
        root.mkdir()
        previous = None
        for target, mode in (('leaf', 'stream'), ('changed', 'update')):
            source = f'def {target}():\n    return 1\n\ndef caller():\n    return {target}()\n'
            (root / 'probe.py').write_text(source, encoding='utf-8')
            graph = build_graph(root, Path(work) / mode, previous_raw=previous)
            metadata = graph['metadata']
            integration = metadata['integration']
            labels = {node['id']: node['label'] for node in graph['nodes']}
            calls = [(labels[edge['source']], labels[edge['target']])
                     for edge in graph['edges'] if edge['relation'] == 'calls']
            if (integration['engineFingerprint'] != info['engineFingerprint']
                    or integration['mode'] != mode or calls != [('caller()', target + '()')]):
                raise ValueError(f'Code Tree failed the {mode} call check')
            previous = metadata['rawGraphPath']
            with Path(previous).with_name('facts.cti').open('rb') as handle:
                if handle.read(10) != b'\x08\0\0\0' + CURRENT_INDEX.encode('ascii'):
                    raise ValueError('Code Tree wrote an unexpected index format')
        return info


def _publish_pair(folder: Path, directory: Path, key: str) -> None:
    """Reuse intact releases or quarantine a damaged copy before repairing the same slot."""
    destination = checked_path(directory, key)
    if not destination.exists():
        folder.rename(destination)
        return
    try:
        if Engine.at(destination).fingerprint() == key:
            return
    except (OSError, ValueError):
        # A missing file or a link also makes this slot unusable. Never follow or delete it.
        pass
    damaged = directory / f'.damaged-{uuid4().hex}'
    destination.rename(damaged)
    try:
        folder.rename(destination)
    except OSError:
        damaged.rename(destination)
        raise


def _install(data_dir: Path, source: Path) -> dict:
    """Stage only the selected pair and atomically switch the pointer after the checks."""
    if sys.platform not in ('darwin', 'linux'):
        raise ValueError('Установка Code Tree поддерживается на macOS и Linux.')
    source = source.expanduser().resolve(strict=True)
    original = Engine.at(source)
    directory = profile_directory(data_dir)
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    pointer = checked_path(directory, 'active', directory=False)
    with TemporaryDirectory(dir=directory, prefix='.install-') as work:
        folder = Path(work) / 'pair'
        folder.mkdir(mode=0o700)
        for asset in (original.binary, original.library):
            path = folder / asset.name
            shutil.copy2(asset, path)
            path.chmod(0o500)
        engine = Engine.at(folder)
        key = engine.fingerprint()
        if original.fingerprint() != key:
            raise ValueError('Пакет Code Tree изменился при копировании.')
        result = _probe(engine)
        if result['engineFingerprint'] != key or engine.fingerprint() != key:
            raise ValueError('Пакет Code Tree изменился при проверке.')
        _publish_pair(folder, directory, key)
        marker = Path(work) / 'active'
        marker.write_bytes(key.encode('ascii'))
        marker.replace(pointer)
        return result


def manage(data_dir: Path, *, install=None, reset=False) -> dict:
    """Inspect the profile or change its selection only while the server lock is free."""
    if not reset and install is None:
        engine = selected_engine(data_dir)
        with bind_engine(engine):
            return _details(engine)
    with ProcessLock(data_dir / 'server.lock'):
        if reset:
            # Validate the fallback before removing the override, even on a source checkout.
            result = _probe(None)
            checked_path(profile_directory(data_dir), 'active', directory=False).unlink(missing_ok=True)
        else:
            result = _install(data_dir, install)
        return dict(result, activation='next-start')
