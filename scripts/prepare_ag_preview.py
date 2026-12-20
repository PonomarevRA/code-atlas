"""Create an offline Linux root for Atlas preview using a trusted host Python and ag-container."""

import argparse
import compileall
import os
from importlib.util import find_spec
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig

ATLAS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ATLAS))
from atlas.language_analysis.ag_worker import SOURCES, revision


def copy_libraries(root, binary):
    """Copy the loader and linked libraries of a trusted interpreter or extension only."""
    output = subprocess.check_output(['/usr/bin/ldd', str(binary)], text=True)
    for row in output.splitlines():
        if 'not found' in row:
            raise RuntimeError('Unresolved library in the installed Python runtime')
        name = row.partition('=>')[2].strip() if '=>' in row else row.strip()
        if name.startswith('/'):
            source = Path(name.split()[0])
            # The isolated root has no ld.so.cache. Keep the ELF loader at its original
            # path and resolve shared libraries from libc's default directories.
            if source.name.startswith('ld-'):
                target = root / Path(os.path.normpath(source)).relative_to('/')
            else:
                target = root / 'lib' / source.name
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copyfile(source, target)
                target.chmod(0o755)


def copy_modules(source, destination):
    """Copy just Python modules and extension binaries, without caches, links or unrelated packages."""
    excluded = {'site-packages', 'dist-packages', '__pycache__', 'test', 'tests',
                'ensurepip', 'idlelib', 'tkinter', 'turtledemo'}
    if destination.resolve().is_relative_to(source.resolve()):
        raise ValueError('Preview destination overlaps an input package')
    for folder, dirs, files in os.walk(source):
        dirs[:] = [d for d in dirs if d not in excluded and not d.startswith('config-')]
        base = Path(folder)
        target = destination / base.relative_to(source)
        target.mkdir(parents=True, exist_ok=True)
        for name in files:
            # Avoid bringing GUI, database and TLS libraries into a local syntax reader.
            if base.name == 'lib-dynload' and name.split('.')[0] in {
                '_tkinter', '_sqlite3', '_ssl', '_dbm', '_gdbm', '_curses', '_curses_panel',
                '_ctypes', 'readline', '_testcapi', '_testinternalcapi',
            }:
                continue
            if name.endswith(('.py', '.so')) and not (base / name).is_symlink():
                shutil.copyfile(base / name, target / name)


def prepare(runtime, home):
    """Populate a new dedicated directory. Write the completion marker last."""
    if sys.platform != 'linux' or not home.is_absolute() or not runtime.is_file():
        raise ValueError('Use Linux, an installed ag-container binary and a new absolute directory')
    home.mkdir(mode=0o700)
    shutil.copyfile(runtime, home / 'ag-container')
    (home / 'ag-container').chmod(0o500)
    root = home / 'root'
    app = root / 'app'
    for name in SOURCES:
        relative = Path('atlas') / (name + '.py')
        (app / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ATLAS / relative, app / relative)
    python = root / 'usr/local/bin/python3'
    python.parent.mkdir(parents=True)
    shutil.copy(sys.executable, python)
    stdlib = root / 'usr/local/lib' / ('python%d.%d' % sys.version_info[:2])
    copy_modules(Path(sysconfig.get_path('stdlib')), stdlib)
    for package in ('tree_sitter', 'tree_sitter_javascript', 'tree_sitter_typescript',
                    'tree_sitter_java', 'tree_sitter_go'):
        spec = find_spec(package)
        if not spec or not spec.origin:
            raise ValueError('Missing installed grammar: ' + package)
        copy_modules(Path(spec.origin).parent, app / package)
    copy_libraries(root, python)
    for extension in [*app.rglob('*.so'), *stdlib.rglob('*.so')]:
        copy_libraries(root, extension)
    # The worker cannot create bytecode in its read-only root. Compile once at preparation.
    if not compileall.compile_dir(root, ddir='/', quiet=1):
        raise RuntimeError('Preview bytecode preparation failed')
    (home / 'revision').write_text(revision(app / 'atlas') + '\n')
    print('Prepared', home)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runtime', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    prepare(args.runtime.resolve(strict=True), args.destination)
