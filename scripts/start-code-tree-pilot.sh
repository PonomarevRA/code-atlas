#!/bin/sh
# Use an independent registry and never change the installed Atlas runtime.
set -eu
root=$(CDPATH='' cd "$(dirname "$0")/.." && pwd -P)
cd "$root"
export ATLAS_GRAPH_PROVIDER=code-tree
export ATLAS_CODE_TREE_BIN="${ATLAS_CODE_TREE_BIN:-$(dirname "$root")/code-tree/out/native/code-tree}"
# Keep the 0.1 catalog separate from both production and the older CLI pilot.
export ATLAS_DATA_DIR="$root/outputs/code-tree-pilot/v01"
default_python="$root/outputs/code-tree-pilot/venv/bin/python"
if [ ! -x "$default_python" ]; then
    default_python="$root/.venv/bin/python"
fi
python="${ATLAS_PILOT_PYTHON:-$default_python}"
port="${ATLAS_PILOT_PORT:-8795}"
if [ ! -x "$python" ] || [ ! -x "$ATLAS_CODE_TREE_BIN" ]; then
    echo 'Set ATLAS_PILOT_PYTHON and ATLAS_CODE_TREE_BIN to installed executables.' >&2
    exit 1
fi
case "$ATLAS_CODE_TREE_BIN" in
    /*) ;;
    *) echo 'ATLAS_CODE_TREE_BIN must be absolute.' >&2; exit 1 ;;
esac
"$python" -c 'from atlas.code_tree_adapter import check_installation; print(check_installation())'
exec "$python" -m atlas.cli --data-dir "$ATLAS_DATA_DIR" --port "$port" --no-open
