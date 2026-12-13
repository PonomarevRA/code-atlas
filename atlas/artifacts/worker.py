"""Private subprocess entry point for bounded static readers. Never import a target by name."""

import json
from pathlib import Path
import sys


def parse(path, symbol_id):
    """Select an installed reader by signature and a fixed export schema."""
    from . import native
    with path.open('rb') as stream:
        prefix = stream.read(4096)
    kind = native.detect(prefix)
    if kind == 'jvm':
        from . import jvm as reader
    elif kind:
        reader = native
    elif prefix.lstrip().startswith(b'{'):
        from . import ghidra as reader
        from . import profile
        data = json.loads(path.read_bytes())
        if data.get('schema') == 'atlas.profile.v1':
            return profile.analyze(data)
        del data
    else:
        from . import jit as reader
    return reader.analyze(path, symbol_id=symbol_id)


def main():
    """Write one machine-readable object. Parser errors never echo user bytes to the host."""
    data = parse(Path(sys.argv[1]), sys.argv[2] or None)
    json.dump(data, sys.stdout, ensure_ascii=False, allow_nan=False)


if __name__ == '__main__':
    main()
