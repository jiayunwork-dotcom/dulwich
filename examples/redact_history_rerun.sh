#!/bin/sh
# Reproduce the history-redaction tests and end-to-end demo.
# No network access is needed once Dulwich's dependencies are installed.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

cd "$ROOT"
PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" \
  python3 -m unittest tests.test_history_redaction -v

PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" \
  python3 examples/redact_history_demo.py "$@"
