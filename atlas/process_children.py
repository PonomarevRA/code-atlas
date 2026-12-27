"""Enumerate descendants of a known process without scanning the host on macOS."""
from functools import cache
import sys

_MAX_OBSERVED_PROCESSES = 16384


@cache
def _darwin_list_children():
    """Load Darwin's direct-parent process enumeration once per host process."""
    import ctypes

    function = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True).proc_listchildpids
    function.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
    function.restype = ctypes.c_int
    return function


def _darwin_descendants(process, psutil):
    """Walk direct children with bounded buffers and verify that each child still belongs to its parent."""
    import ctypes
    import errno

    try:
        list_children = _darwin_list_children()
    except (AttributeError, OSError) as error:
        raise PermissionError('Darwin process monitor unavailable') from error
    buffer = (ctypes.c_int * 64)()
    pending = [process.pid]
    seen = {process.pid}
    while pending:
        parent = pending.pop()
        while True:
            ctypes.set_errno(0)
            count = list_children(parent, buffer, ctypes.sizeof(buffer))
            error = ctypes.get_errno()
            if count <= 0 and error not in (0, errno.ESRCH):
                raise PermissionError('Darwin child process enumeration unavailable')
            if count < len(buffer):
                break
            if len(buffer) >= _MAX_OBSERVED_PROCESSES:
                raise PermissionError('Darwin child process enumeration incomplete')
            buffer = (ctypes.c_int * (2 * len(buffer)))()
        for pid in buffer[:max(0, count)]:
            if pid <= 0 or pid in seen:
                continue
            try:
                child = psutil.Process(pid)
                if child.ppid() != parent:
                    continue
            except psutil.NoSuchProcess:
                continue
            if len(seen) >= _MAX_OBSERVED_PROCESSES:
                raise PermissionError('Darwin process tree enumeration incomplete')
            seen.add(pid)
            pending.append(pid)
            yield child


def descendants(process, psutil):
    """Use an OS-specific child query where a whole-host process scan is restricted."""
    if sys.platform == 'darwin':
        return _darwin_descendants(process, psutil)
    return process.children(recursive=True)
