"""Run the packaged offline check without inheriting a development Python setup."""

import json
import os
from pathlib import Path
import subprocess
import sys


def main() -> None:
    """Fail release validation if the actual standalone executable fails its check."""
    root = Path(__file__).resolve().parent.parent
    name = 'CodeAtlas.exe' if os.name == 'nt' else 'CodeAtlas'
    executables = [root / 'dist' / 'CodeAtlas' / name]
    if sys.platform == 'darwin':
        executables.append(root / 'dist' / 'Code Atlas.app' / 'Contents' / 'MacOS' / 'CodeAtlas')
    environment = dict(os.environ)
    for key in ('PYTHONHOME', 'PYTHONPATH', 'ATLAS_GRAPH_PROVIDER', 'ATLAS_CODE_TREE_BIN', 'ATLAS_CODE_TREE_LIB'):
        environment.pop(key, None)
    expected_provider = environment.pop('ATLAS_EXPECT_GRAPH_PROVIDER', None)
    # Workers must use the embedded executable, never discover Python via PATH.
    environment['PATH'] = ''
    for executable in executables:
        result = subprocess.run([str(executable), '--native-document-check'], env=environment,
                                stdout=subprocess.PIPE, encoding='utf-8', timeout=240)
        print(result.stdout, end='')
        result.check_returncode()
        if expected_provider:
            actual_provider = json.loads(result.stdout)['graphProvider']
            if actual_provider != expected_provider:
                raise RuntimeError(f'{executable}: expected {expected_provider}, got {actual_provider}')


if __name__ == '__main__':
    main()
