#!/bin/sh
root=$(CDPATH= cd "$(dirname "$0")/../.." && pwd -P) || exit 2
python="$root/.venv/bin/python"
if [ ! -x "$python" ]; then
    printf '%s\n' 'OBS hook requires the project interpreter at .venv/bin/python.' >&2
    exit 2
fi

unset PYTHONHOME PYTHONPATH PYTHONUSERBASE
"$python" "$root/.codex/hooks/project_gate.py" "$@" || exit 2
