"""Resolve the optional Atlas graph accelerator next to this installed module."""

import ctypes
from functools import lru_cache
import os
from pathlib import Path
import sys


@lru_cache(maxsize=1)
def _open_library():
    """Use an absolute package path, with no lookup in the project being analyzed."""
    suffix = {'darwin': '.dylib', 'win32': '.dll'}.get(sys.platform, '.so')
    path = Path(__file__).resolve().with_name('_atlas_graph' + suffix)
    try:
        return ctypes.CDLL(str(path))
    except OSError:
        return None


def load_library():
    """Allow deployments to disable both optional kernels without changing stored maps."""
    if os.environ.get('ATLAS_NATIVE_GRAPH') == '0':
        return None
    return _open_library()
