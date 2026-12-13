"""Import CoreCLR JitDisasm logs without running an application or merging compilations."""

import re
from hashlib import file_digest

_HEADER = re.compile(r'^;\s*Assembly listing for method (.+?)(?: \(([^()]*)\))?\s*$')
_SIZE = re.compile(r'^;\s*Total bytes of code (\d+)')
_ARCH = re.compile(r'\b(ARM64|X64|AMD64|X86|ARM)\b', re.I)
_ADDRESS = re.compile(r'^[ \t]*[0-9A-Fa-f]{12,16}:[ \t]+', re.M)


def analyze(path, *, symbol_id=None):
    """Preserve raw text, order, architectures and incomplete sections, even for identical names."""
    symbols, section, diagnostics = [], [], []
    architectures = set()
    with path.open('rb') as stream:
        digest = file_digest(stream, 'sha256').hexdigest()
    header = None

    def flush():
        """Close a single occurrence, keeping the raw file order as its identity."""
        if header is None:
            return
        if len(symbols) >= 10000:
            raise ValueError('Too many compilations')
        name, tier = header.groups()
        raw = ''.join(section)
        arch, pgo = 'unknown', None
        for line in section:
            if line.startswith('; Emitting') and (match := _ARCH.search(line)):
                arch = match[0].upper()
            if line.startswith('; No PGO'):
                pgo = False
            elif line.startswith('; optimized using') and 'PGO' in line:
                pgo = True
        architectures.add(arch)
        size = next((int(match[1]) for line in section if (match := _SIZE.match(line))), None)
        if size is None and len(diagnostics) < 10:
            diagnostics.append(f'Incomplete compilation #{len(symbols) + 1}')
        key = f'jit:{digest}:{len(symbols)}'
        detail = {'listing': raw, 'normalized': _ADDRESS.sub('', raw)} if symbol_id == key else {}
        symbols.append(dict(id=key, name=name, kind='compilation', representations=detail,
                            metadata=dict(tier=tier or 'unknown', architecture=arch,
                                          pgo=pgo, codeBytes=size,
                                          ordinal=len(symbols) + 1)))

    with path.open(encoding='utf-8-sig', newline='') as stream:
        for line in stream:
            if len(line) > 16384:
                raise ValueError('Listing line too long')
            match = _HEADER.match(line.rstrip('\r\n'))
            if match:
                flush()
                header, section = match, []
            if header:
                section.append(line)
    flush()
    if symbol_id:
        symbols = [item for item in symbols if item['id'] == symbol_id]
    if not symbols:
        raise ValueError('No matching JIT listing')
    return dict(format='jit', architecture=next(iter(architectures)) if len(architectures) == 1 else 'mixed',
                metadata={'identity': 'log + ordinal only'}, symbols=symbols, diagnostics=diagnostics)
