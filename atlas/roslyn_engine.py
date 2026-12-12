"""Resolve a host-owned Roslyn bridge and exchange bounded batches of captured C# text."""
from hashlib import sha256
from itertools import islice
import json
import os
from pathlib import Path, PurePosixPath

from .mod_analysis import active_semantic_rules
from .mod_store import ModStore
from .roslyn_cache import _valid_variant
from .semantic_engine_settings import SemanticEngineSettings
from .semantic_process import SemanticProcessError, discover_executable, run_bounded
from .semantic_providers.roslyn import RoslynProvider
from .semantic_providers.roslyn_context import _version

_PROTOCOL = 'atlas-roslyn-bulk-v1'
_ASSEMBLIES = ('Microsoft.CodeAnalysis.dll', 'Microsoft.CodeAnalysis.CSharp.dll')
_MIB = 1024 * 1024


def _dotnet(paths):
    """Use only the user's explicit host preference or installed runtimes on absolute host paths."""
    name = 'dotnet.exe' if os.name == 'nt' else 'dotnet'
    roots = [os.environ.get('DOTNET_ROOT', '')]
    if os.name == 'nt':
        roots.append(str(Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'dotnet'))
    else:
        roots.extend(['/usr/local/share/dotnet', '/usr/share/dotnet'])
    roots.extend(os.environ.get('PATH', '').split(os.pathsep))
    if paths.get('dotnetPath'):
        return discover_executable(name, explicit=paths['dotnetPath'])
    # Avoid implicit current-directory executable lookup on Windows.
    for root in roots:
        if Path(root).is_absolute():
            candidate = discover_executable(name, explicit=Path(root) / name)
            if candidate:
                return candidate
    return None


def _compiler(dotnet, paths):
    """Choose a complete stable SDK, honoring an explicit selection even if it is broken."""
    if paths.get('sdkPath'):
        candidates = [Path(paths['sdkPath'])]
    else:
        directory = dotnet.resolve().parent / 'sdk'
        if not directory.is_dir():
            return None
        installed = [sdk for sdk in islice(directory.iterdir(), 64) if _version(sdk)]
        candidates = sorted(installed, key=_version, reverse=True)
    for sdk in candidates:
        directory = sdk / 'Roslyn/bincore'
        if all((directory / name).is_file() for name in _ASSEMBLIES):
            return directory.resolve()
    return None


def _fingerprint(declaration, command, binaries):
    """Detect in-place upgrades without tying cache identity to unrelated mods or input file lists."""
    digest = sha256(json.dumps([_PROTOCOL, declaration, command], sort_keys=True).encode())
    for path in binaries:
        content = sha256()
        with path.open('rb') as binary:
            while chunk := binary.read(128 * 1024):
                content.update(chunk)
        digest.update(content.digest())
    return digest.hexdigest()


def resolve_engine(mods: ModStore, data_dir: Path, inventory: dict) -> tuple[list[str], str]:
    """Freeze activation and compiler identity for one map, returning a safe fallback reason on failure."""
    try:
        rules = active_semantic_rules(mods, inventory={'truncated': False, **inventory})
        declaration = next((p for p in rules['semanticProviders']
                            if p['language'] == 'csharp' and p['strategy'] == 'roslyn-local-v1'), None)
        if not declaration:
            return [], 'roslyn-inactive'
        paths = SemanticEngineSettings(data_dir).read().get(declaration['modId'], {})
        dotnet = _dotnet(paths)
        if not dotnet:
            return [], 'dotnet-missing'
        bridge = RoslynProvider('bulk', worker_path=paths.get('workerPath'))._worker()
        config = bridge.with_suffix('.runtimeconfig.json')
        if not bridge.is_file() or not config.is_file():
            return [], 'atlas-roslyn-bridge-missing'
        compiler = _compiler(dotnet, paths)
        if not compiler:
            return [], 'roslyn-sdk-missing'
        command = [str(dotnet), str(bridge), '--roslyn', str(compiler), '--bulk']
        binaries = [dotnet, bridge, config, *(compiler / name for name in _ASSEMBLIES)]
        return command, _fingerprint(declaration, command, binaries)
    except (OSError, ValueError, RuntimeError):
        return [], 'roslyn-configuration-unavailable'


def _validate_request(files):
    """Reject ambiguous identities before sending source, allowing one path in distinct cohorts."""
    if not isinstance(files, list) or not 1 <= len(files) <= 256:
        raise ValueError('roslyn-file-budget')
    seen = set()
    for file in files:
        if not isinstance(file, dict) or not isinstance(file.get('text'), str):
            raise ValueError('roslyn-invalid-source')
        path, cohort = file.get('path'), file.get('cohort', '')
        if not isinstance(path, str) or not isinstance(cohort, str):
            raise ValueError('roslyn-invalid-path')
        relative = PurePosixPath(path)
        if (relative.is_absolute() or '..' in relative.parts or relative.suffix.lower() != '.cs'
                or relative.as_posix() != path or any(c in path for c in ('\\', ':', '\0'))
                or (cohort, path) in seen):
            raise ValueError('roslyn-invalid-path')
        seen.add((cohort, path))


def _valid_result(row, path):
    """Accept an empty file or an isolated worker failure only when neither claims any facts."""
    if (not isinstance(row, dict) or row.get('path') != path
            or set(row) != {'path', 'ok', 'reason', 'nodes', 'edges', 'calls'}):
        return False
    if row['nodes']:
        return _valid_variant(row)
    if any(row[key] != [] for key in ('nodes', 'edges', 'calls')):
        return False
    return (row['ok'] is True and row['reason'] == ''
            or row['ok'] is False and isinstance(row['reason'], str) and bool(row['reason']))


def invoke(command: list[str], files: list[dict], bind: bool) -> list[dict]:
    """Run one worker and reject incomplete or misordered protocol replies before graph projection."""
    if (len(command) != 5 or command[2] != '--roslyn' or command[4] != '--bulk'
            or not all(isinstance(command[i], str) and Path(command[i]).is_absolute() for i in (0, 1, 3))
            or type(bind) is not bool):
        raise ValueError('roslyn-invalid-command')
    _validate_request(files)
    payload = json.dumps({'files': files, 'bind': bind}, ensure_ascii=False, separators=(',', ':')).encode()
    if len(payload) > 4 * _MIB:
        raise ValueError('roslyn-input-budget')
    result = run_bounded(command, cwd=Path(command[1]).parent, timeout=45, input_bytes=payload,
                         max_output_bytes=32 * _MIB, memory_bytes=768 * _MIB)
    if result.returncode:
        raise SemanticProcessError('roslyn-worker-failed')
    try:
        reply = json.loads(result.stdout)
        if not isinstance(reply, dict) or reply.get('protocol') != _PROTOCOL:
            raise ValueError('roslyn-protocol')
        rows = reply.get('files')
        if not isinstance(rows, list) or len(rows) != len(files):
            raise ValueError('roslyn-result-count')
        for file, row in zip(files, rows):
            if not _valid_result(row, file['path']):
                raise ValueError('roslyn-invalid-result')
        return rows
    except (RecursionError, TypeError) as error:
        raise ValueError('roslyn-invalid-result') from error
