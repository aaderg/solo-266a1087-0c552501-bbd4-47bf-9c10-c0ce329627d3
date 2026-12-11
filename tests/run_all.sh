#!/bin/sh
# Run the full test suite with isolated interpreters.
set -eu
cd "$(dirname "$0")/.."
python3 -I tests/test_zipcheck.py
python3 -I tests/test_service.py
python3 -I tests/restart_race.py
python3 -I tests/test_v2_semantics.py
