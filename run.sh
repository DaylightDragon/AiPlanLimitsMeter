#!/bin/sh
# Launch OpenCode Limits Meter from this checkout.
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec env PYTHONPATH="$DIR/src${PYTHONPATH:+:$PYTHONPATH}" "${PYTHON:-python3}" -m opencode_limits_meter "$@"
