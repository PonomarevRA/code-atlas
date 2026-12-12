#!/bin/sh
# Install the scanner dependencies in a fresh CI-only venv and read Git blobs.
set -eu

if [ "$#" -ne 5 ]; then
    echo 'Usage: run.sh REPOSITORY BASE_SHA HEAD_SHA OUTPUT_DIR VENV_DIR' >&2
    exit 2
fi

# Resolve caller-relative locations before switching to the trusted scanner.
case "$1" in /*) repo=$1 ;; *) repo=$PWD/$1 ;; esac
case "$4" in /*) output=$4 ;; *) output=$PWD/$4 ;; esac
case "$5" in /*) venv=$5 ;; *) venv=$PWD/$5 ;; esac
threshold=${ATLAS_HEALTH_MIN_SCORE_DROP-5}
case "$threshold" in
    [1-9]|[1-9][0-9]|100) ;;
    *) echo 'ATLAS_HEALTH_MIN_SCORE_DROP must be an integer from 1 to 100.' >&2; exit 2 ;;
esac
if [ -e "$venv" ] || [ -L "$venv" ]; then
    echo 'Atlas Health needs a new virtual environment directory.' >&2
    exit 2
fi

plugin_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
atlas_root=$(CDPATH='' cd -- "$plugin_dir/../.." && pwd)
cd "$atlas_root"

python3.12 -I -m venv "$venv"
"$venv/bin/python" -I -m pip --isolated --disable-pip-version-check install \
    --only-binary=:all: -r "$plugin_dir/requirements.txt"
exec "$venv/bin/python" -E -s -B -m atlas.ci_health \
    --repo "$repo" --base "$2" --head "$3" --output "$output" --min-score-drop "$threshold"
