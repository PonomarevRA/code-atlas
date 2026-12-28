"""Build the optional C++17 Atlas graph kernels without changing the Code Tree ABI."""

import argparse
import os
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]


def build(output_dir: Path) -> Path:
    """Compile for the running interpreter and publish only a successfully linked library."""
    output_dir.mkdir(parents=True, exist_ok=True)
    sources = [ROOT / 'native' / name for name in ('page_offsets.cpp', 'grouping_weights.cpp')]
    suffix = {'darwin': '.dylib', 'win32': '.dll'}.get(sys.platform, '.so')
    target = output_dir.resolve() / ('_atlas_graph' + suffix)
    compiler = os.environ.get('CXX') or ('cl' if sys.platform == 'win32' else 'c++')
    with TemporaryDirectory(dir=target.parent) as directory:
        staged = Path(directory) / target.name
        if sys.platform == 'win32':
            args = [compiler, '/std:c++17', '/O2', '/EHsc', '/LD', *sources, '/Fe:' + str(staged)]
        else:
            flags = ['-dynamiclib', '-arch', platform.machine()] if sys.platform == 'darwin' else ['-shared']
            # PyInstaller can select the CLT compiler directly, bypassing the SDK-aware driver.
            if sys.platform == 'darwin' and not os.environ.get('SDKROOT'):
                sdk = subprocess.check_output(['/usr/bin/xcrun', '--sdk', 'macosx', '--show-sdk-path'], text=True)
                flags.extend(['-isysroot', sdk.strip()])
            args = [compiler, '-std=c++17', '-O3', '-fPIC', '-Wall', '-Wextra', *flags, *sources, '-o', staged]
        subprocess.run(args, cwd=directory, check=True)
        staged.replace(target)
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'atlas')
    print(build(parser.parse_args().output_dir))
