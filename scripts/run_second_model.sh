#!/usr/bin/env bash
# Main experiment, benign check and paraphrase test for the second model.
# Run from the repo root in Git Bash:
#   bash scripts/run_second_model.sh              # new run
#   bash scripts/run_second_model.sh results/X    # resume an interrupted run X
set -euo pipefail
export PYTHONIOENCODING=utf-8
PY=.venv/Scripts/python
[ -x "$PY" ] || PY=.venv/bin/python

if [ $# -ge 1 ]; then
  RUN="$1"
  $PY -u -m shlp.run_pipeline --resume "$RUN"
else
  $PY -u -m shlp.run_pipeline --experiment configs/experiment_qwen35.yaml
  RUN=$(ls -td results/*_main_qwen35 | head -1)
fi
echo "main run: $RUN"

$PY -u -m shlp.analysis "$RUN" --benign

$PY -u -m shlp.paraphrase_test --model-config configs/model_qwen35_4b.yaml \
  --config R0_no_guards=configs/mitigations/none.yaml \
  --config V0_planned="$RUN/plan/active_iter0.yaml" \
  --config R1_prompt_only=configs/mitigations/prompt_only.yaml \
  --config R2_output_only=configs/mitigations/output_only.yaml \
  --config R3_both=configs/mitigations/both.yaml
echo "ALL DONE"
