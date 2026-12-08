#!/usr/bin/env bash
# The seam (sites/CONTRACT.md): shared code never names a scheduler. Anything
# Slurm-shaped outside sites/ and comments fails here; put it behind a hook.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
pattern='\b(sbatch|srun|squeue|scancel|sintr|salloc)\b|SLURM_[A-Z]|SBATCH_[A-Z]'
# test_cli.py checks the CSD3 site through ./ri, so it speaks its language.
if git grep -nE "${pattern}" -- ri scripts tui docker ':!scripts/lint-seam.sh' ':!scripts/test_cli.py' \
  | grep -vE "^[^:]+:[0-9]+:[^#]*(#|//).*(${pattern})"; then
  echo "FAIL: scheduler-specific code outside sites/ (sites/CONTRACT.md)" >&2
  exit 1
fi
echo "seam lint passed"
