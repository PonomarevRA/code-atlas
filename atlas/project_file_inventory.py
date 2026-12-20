"""Ограниченный список файлов для декларативного выбора анализаторов, без чтения кода."""
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import subprocess
import threading

from .project_discovery_io import discovery_directory

MAX_FILES = 20000
MAX_PATH_BYTES = 2 * 1024 * 1024
SKIP_DIRECTORIES = {'.git', 'node_modules', '.venv', 'venv', 'vendor', '__pycache__', '.atlas', 'obj', 'bin'}


def _git_files(root: Path, byte_limit: int = MAX_PATH_BYTES, *, deleted=False) -> tuple[bytes, bool] | None:
    """Git учитывает ignore; fsmonitor/hooks отключены, вывод и время ограничены."""
    command = ['git', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull,
               '-C', str(root), 'ls-files', *(['--deleted'] if deleted else ['--cached', '--others', '--exclude-standard']),
               '-z', '--', '.']
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    timer = threading.Timer(10, process.kill)
    timer.start()
    data = bytearray()
    try:
        while len(data) <= byte_limit:
            block = process.stdout.read1(min(65536, byte_limit + 1 - len(data)))
            if not block:
                break
            data.extend(block)
        limited = len(data) > byte_limit
        if limited:
            process.kill()
        returncode = process.wait()
        if returncode and not limited:
            return None
        return bytes(data[:byte_limit]), limited
    finally:
        timer.cancel()
        process.stdout.close()
        if process.poll() is None:
            process.kill()
            process.wait()


def _walk_files(root: Path, file_limit: int = MAX_FILES, directory_limit: int = 5000) -> tuple[list[str], bool]:
    """Fallback для папок без Git; скрытые/служебные каталоги не обходятся."""
    pending, files, directories = [PurePosixPath('.')], [], 0
    while pending and len(files) < file_limit and directories < directory_limit:
        relative = pending.pop()
        directories += 1
        prefix = relative.as_posix() + '/' if relative.parts else ''
        try:
            with discovery_directory(root, relative) as directory:
                with os.scandir(directory) as entries:
                    for index, entry in enumerate(entries):
                        if index >= 4096:
                            return sorted(files), True
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name not in SKIP_DIRECTORIES and not entry.name.startswith('.'):
                                pending.append(relative / entry.name)
                        elif entry.is_file(follow_symlinks=False):
                            files.append(prefix + entry.name)
                            if len(files) >= file_limit:
                                return sorted(files), True
        except OSError:
            return sorted(files), True
    return sorted(files), bool(pending)


def project_file_inventory(root: Path, *, large: bool = False) -> dict:
    """Фиксирует только имена; Git ignore соблюдается в Git, fallback явно ограничен."""
    root = Path(root)
    # Large inventories are opt-in. Keep the standard mod discovery budget unchanged.
    file_limit = 150_000 if large else MAX_FILES
    byte_limit = 32 * 1024 * 1024 if large else MAX_PATH_BYTES
    scanned = _git_files(root, byte_limit) if large else _git_files(root)
    warnings = []
    if scanned is None:
        names, limited = _walk_files(root, file_limit, 50_000 if large else 5000)
        mode = 'directory-fallback'
        warnings.append('Без Git: действуют исключения служебных каталогов; правила gitignore не применены.')
    else:
        data, limited = scanned
        parts = data.split(b'\0')
        if parts[-1]:
            parts.pop()  # Никогда не превращать обрезанный путь в другой файл.
            limited = True
        # The index still lists unstaged deletions. Preserve errors for unreadable
        # files and symlinks by removing only paths Git reports as deleted.
        removed = set()
        if large:
            deleted = _git_files(root, byte_limit, deleted=True)
            if deleted is not None and not deleted[1]:
                removed.update(deleted[0].split(b'\0'))
        names = [os.fsdecode(value) for value in parts if value and value not in removed]
        mode = 'git-files'
    safe = set()
    for name in names:
        try:
            name.encode('utf-8')
        except UnicodeError:
            limited = True
            continue
        if name.startswith('/') or '\\' in name or ':' in name:
            continue
        parts = name.split('/')
        if '..' in parts or not SKIP_DIRECTORIES.isdisjoint(parts):
            continue
        # Git и scandir уже дают нормальные пути. Сохраняем нормализацию нестандартных имён.
        if '' in parts or '.' in parts:
            name = PurePosixPath(name).as_posix()
        safe.add(name)
    files = sorted(safe)[:file_limit]
    limited |= len(safe) > file_limit
    fingerprint = sha256(('\0'.join(files) + f'\0{mode}:{limited}').encode('utf-8', errors='surrogateescape')).hexdigest()
    return {'version': 'project-files-v1', 'files': files, 'fingerprint': fingerprint,
            'mode': mode, 'truncated': limited, 'warnings': warnings}
