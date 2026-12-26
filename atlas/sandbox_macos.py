"""Apply the built-in macOS Seatbelt profile to Atlas and its child interpreters."""

from pathlib import Path
import os
import sys

from .runtime_paths import resource_root


EXECUTABLE = Path('/usr/bin/sandbox-exec')

# Paths are profile parameters, never interpolated into Scheme source.
PROFILE = """
(version 1)
(deny default)
(import "dyld-support.sb")
(allow process-fork)
(allow process-exec (literal (param "EXEC")) (literal (param "FRAMEWORK")))
(allow signal (target self))
(allow sysctl-read)
(allow mach-lookup (global-name "com.apple.system.logger")
                   (global-name "com.apple.system.opendirectoryd.libinfo")
                   (global-name "com.apple.system.notification_center"))
(allow file-read-metadata)
(allow file-read* (literal (param "ROOT")) (literal (param "SCRATCH"))
                  (subpath (param "DESKTOP")))
(allow file-read* file-map-executable
    (subpath "/System/Library") (subpath "/usr/lib") (subpath "/usr/share")
    (subpath "/private/var/db/timezone")
    (subpath (param "BASE")) (subpath (param "RUNTIME"))
    (subpath (param "APP")) (subpath (param "MODS")) (subpath (param "RESOURCES"))
    (literal (param "EXEC")))
(allow file-read* (subpath (param "SOURCE")) (literal "/dev/urandom")
                  (literal "/dev/random") (literal "/private/etc/localtime"))
(allow file-read* file-write* (subpath (param "STATE")) (literal "/dev/null"))
"""

# Native ARM64 installs do not need Intel translation or Homebrew libraries.
INTEL_PROFILE = """
(allow mach-lookup (global-name "com.apple.oahd"))
(allow file-read* file-map-executable
    (subpath "/Library/Apple/usr/libexec/oah") (subpath "/usr/libexec/rosetta")
    (subpath "/Library/Apple/usr/share/rosetta") (subpath "/private/var/db/oah")
    (subpath "/usr/local/Cellar"))
"""


# Only the graph worker may execute the pinned CLI. Other sandboxes keep the base policy.
CODE_TREE_PROFILE = """
(allow process-exec (literal (param "TREE_BIN")))
(allow file-read* file-map-executable
    (literal (param "TREE_BIN")) (literal (param "TREE_LIB")))
"""


def command(source, state, worker, *, code_tree=None):
    """Read only the staged source, installed runtime, bundled data and required system libraries."""
    resources = resource_root()
    runtime = Path(sys.prefix).resolve()
    base = Path(sys.base_prefix).resolve()
    if getattr(sys, 'frozen', False):
        runtime = base = resources.resolve()
    paths = {'SOURCE': source, 'STATE': state, 'EXEC': sys.executable,
             'SCRATCH': state.parent,
             'ROOT': resources, 'DESKTOP': resources / 'desktop_support',
             'FRAMEWORK': base / 'Resources/Python.app/Contents/MacOS/Python',
             'BASE': base, 'RUNTIME': runtime, 'APP': resources / 'atlas',
             'MODS': resources / 'mods', 'RESOURCES': resources / 'resources'}
    profile = PROFILE
    if code_tree is not None:
        paths['TREE_BIN'], paths['TREE_LIB'] = code_tree
        profile += CODE_TREE_PROFILE
    if os.uname().machine == 'x86_64':
        profile += INTEL_PROFILE
    elif base.is_relative_to('/opt/homebrew/Cellar'):
        profile += '(allow file-read* file-map-executable (subpath "/opt/homebrew/Cellar"))'
    args = [str(EXECUTABLE), '-p', profile]
    for name, path in paths.items():
        args.append(f'-D{name}={Path(path).resolve()}')
    return [*args, '--', *worker]


def verify(source, state):
    """Check OS denials on the actual worker before starting a parser or handling MCP input."""
    import ctypes
    check = ctypes.CDLL('/usr/lib/libsandbox.dylib').sandbox_check
    check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    check.restype = ctypes.c_int
    if check(os.getpid(), b'network-outbound', 0) != 1:
        raise PermissionError('Network policy unavailable')
    for target, mode in [(source / '.check', 'xb'), (state.parent / 'private-check', 'rb')]:
        try:
            with target.open(mode):
                pass
        except PermissionError:
            continue
        raise PermissionError('File policy unavailable')
