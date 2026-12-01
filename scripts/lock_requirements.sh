#!/usr/bin/env bash
# security-remediation-plan.md Phase 6 item 4: hash-locked Python deps.
#
# Regenerates, via pip-tools (requires PyPI network access):
#   requirements.lock.txt                 from requirements.txt (backend image, CI)
#   requirements-sandbox-worker.lock.txt  from requirements-sandbox-worker.txt,
#                                         constrained by the first lock, so the
#                                         worker gets the API's exact versions
# Both are `pip install --require-hashes` safe. Run under Python 3.15, the
# images' Python, after touching either input, then commit the result:
#   bash scripts/lock_requirements.sh
#
# CI (.github/workflows/security.yml `lockfile-freshness`) reruns this and
# fails the build if a committed lockfile is stale — that's the enforcement
# mechanism, not this script.
set -euo pipefail
cd "$(dirname "$0")/.."

for name in requirements requirements-sandbox-worker; do
    pip-compile \
        --generate-hashes \
        --allow-unsafe \
        --output-file="$name.lock.txt" \
        "$name.txt"
done
