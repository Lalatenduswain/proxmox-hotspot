#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
for script in install.sh host/hotspot-failover.sh scripts/test.sh tests/test_failover.sh; do bash -n "$script"; done
python3 -B -m unittest discover -s console -p 'test_*.py'
python3 -B -m unittest discover -s tests -p 'test_*.py'
bash tests/test_failover.sh
