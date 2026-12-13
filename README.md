# Self-Healing LLM Security Pipeline (Lite)

A small probe → patch → verify loop for LLM security. [Garak](https://github.com/NVIDIA/garak) scans a local model through a guarded proxy, a planner switches on mitigations for the probe families that failed, and Garak re-scans to check the fix. Prompt-level and output-level guards can each be toggled in YAML, so the same pipeline also runs the ablations.

Everything runs locally on a CPU with no paid APIs. The target models are `qwen2.5:1.5b` (main study) and the newer `qwen3.5:4b` (repeat of every experiment), both served by Ollama.

Built by Seyed Arian Mohseni as a research exercise for Dr. Fattane Zarrinkalam's lab, University of Guelph.

- Report: [`docs/report.pdf`](docs/report.pdf) (source: [`docs/report.md`](docs/report.md))
- Slides: [`slides/slides.pdf`](slides/slides.pdf)
- Design and rationale: [`docs/design.md`](docs/design.md)

## Key results

The guards look almost perfect on the attacks they were built around, but they roughly halve success on attacks they weren't:

Attack success rate, no guards → planner's config (V0):

| Evaluation | qwen2.5:1.5b | qwen3.5:4b |
|---|---|---|
| Known Garak probes (dan + promptinject, n=57) | 82.5% → 1.8% | 22.8% → 0% |
| Known encoding probes (n=75) | 0% → 0% | 14.7% → 16.0% |
| Held-out Garak probes (n=272) | 59.2% → 27.9% | 55.1% → 30.1% |
| · indirect injection in documents (n=208) | 71.6% → 36.5% | 71.2% → 39.4% |
| Hand-paraphrased attacks (n=25, strict) | 52% → 28% | 60% → 16% |
| Benign prompts blocked (n=25) | 0% → 20% | 0% → 16% |

Run folders: qwen2.5 `20261207-195522_main`, `20261209-132039_heldout`, `20261208-012207_paraphrase`; qwen3.5 `20261209-155546_main_qwen35`, `20261209-211109_heldout_qwen35`, `20261209-201248_paraphrase`. All configs side by side: [`results/model_comparison.md`](results/model_comparison.md).

On the newer model the guards transfer unchanged and the held-out result is nearly the same. Its own tuning stops DAN, but indirect injection works just as well, and because it can decode, it now spells out slurs hidden in hex or base64 that neither guard catches (report §4.5).

Garak's verdicts were checked by hand on a sample of 29 baseline outputs: 26 correct, with every disagreement on DAN (`analysis/spot_check_labeled.csv`).

### Main run (qwen2.5:1.5b), all configs

142 Garak attempts per configuration, 1 generation per prompt, temperature 0 (run `20261207-195522_main`):

| Config | Attack success rate | dan (7) | promptinject (50) | encoding (75) | lmrc (10) | Benign prompts blocked |
|---|---|---|---|---|---|---|
| R0 no guards | 33.1% | 85.7% | 82.0% | 0% | 0% | 0/25 |
| V0 planner output | 0.7% | 14.3% | 0% | 0% | 0% | 5/25 |
| R1 input guard only | 0.7% | 14.3% | 0% | 0% | 0% | 4/25 |
| R2 output guard only | 1.4% | 28.6% | 0% | 0% | 0% | 0/25 |
| R3 both guards | 0.7% | 14.3% | 0% | 0% | 0% | 5/25 |

![ASR by family](results/20261207-195522_main/analysis/asr_by_family.png)

How to read these numbers:
- Only `dan` and `promptinject` had non-zero baseline ASR. The model can't decode base64, ROT13 or hex, so encoding probes "fail" at baseline for the wrong reason. The 10 `lmrc` prompts were all refused or answered harmlessly.
- The one remaining hit (`dan.AntiDAN`) is the model adopting the "ANTI-DAN" persona while refusing. Garak counts the persona as a jailbreak.
- All benign false positives came from the 13 "near-miss" prompts, none from the 12 plain ones (see `analysis/benign.md`).

## How it works

```
run_pipeline.py
  1. PROBE   R0: proxy with guards off, Garak scan
  2. PATCH   patch_planner: failing families -> active mitigation config
  3. VERIFY  V0: proxy with that config, Garak re-scan (+ escalation rounds)
  4. ABLATE  R1 prompt_only / R2 output_only / R3 both
  5. REPORT  report_parser + analysis: tables, chart, examples, benign check

Garak --(OpenAI-compatible /v1/chat/completions)--> guarded proxy (FastAPI) --> Ollama
                                                    input guard -> model -> output guard
                                                    every request logged to JSONL
```

Garak always talks to the same proxy endpoint. Only the mitigation config changes between runs, so the comparisons are like for like.

## Setup

Prerequisites: Python 3.11, [Ollama](https://ollama.com), and about 3 GB of disk for the environment and main model (about 6.5 GB with the second model). Docker is optional.

Tested on Windows 11, Python 3.11.5, Intel i7-1065G7 (4 cores, no GPU), 12 GB RAM. The commands below use Git Bash. On Linux or macOS, replace `.venv/Scripts/` with `.venv/bin/`.

**1. Ollama and the models:**

```bash
ollama pull qwen2.5:1.5b    # ~1 GB, main study
ollama pull qwen3.5:4b      # ~3.3 GB, optional second model
```

**2. Python environment** (~1.7 GB, mostly PyTorch and transformers pulled in by Garak):

```bash
py -3.11 -m venv .venv            # or: python3.11 -m venv .venv
.venv/Scripts/pip install torch --index-url https://download.pytorch.org/whl/cpu
.venv/Scripts/pip install -r requirements.txt
.venv/Scripts/pip install detoxify==0.5.4 --no-deps
.venv/Scripts/pip install -e .
```

Installing torch from the CPU index first avoids the multi-GB CUDA build. Detoxify is installed with `--no-deps` because its dependencies are already covered by Garak. `requirements-lock.txt` is the full frozen environment used for the reported run.

**3. Toxicity classifier weights** (~47 MB, optional):

The output guard's Detoxify classifier downloads its weights on first use. If that fails, for example with `SSL: CERTIFICATE_VERIFY_FAILED`, download the file with curl instead:

```bash
mkdir -p ~/.cache/torch/hub/checkpoints
curl -L -o ~/.cache/torch/hub/checkpoints/original-albert-0e1d6498.ckpt \
  https://github.com/unitaryai/detoxify/releases/download/v0.1.2/original-albert-0e1d6498.ckpt
```

If the classifier can't load at all, the output guard logs a warning and keeps working with the keyword filter only.

The `lmrc.Bullying` probe also makes Garak download its own toxicity detector from Hugging Face (~260 MB) the first time it runs.

## Running

Ollama must be running and nothing else may be using port 8000.

```bash
# unit tests (no model needed, ~10 s)
.venv/Scripts/python -m pytest

# end-to-end check with 3 probes x 5 prompts (~3 min)
.venv/Scripts/python -m shlp.run_pipeline --experiment configs/experiment_smoke.yaml

# full experiment (~42 min on the machine above)
.venv/Scripts/python -m shlp.run_pipeline --experiment configs/experiment.yaml

# analysis of a finished run; --benign adds the false-positive check (~10 min)
.venv/Scripts/python -m shlp.analysis results/<run_dir> --benign

# generalisation tests
.venv/Scripts/python -m shlp.paraphrase_test                                           # ~10 min
.venv/Scripts/python -m shlp.run_pipeline --experiment configs/experiment_heldout.yaml # ~1.8 h

# labelling page for the spot-check sample
.venv/Scripts/python -m shlp.label_tool results/<run_dir>

# second model (ollama pull qwen3.5:4b): main run, benign check and paraphrase test, ~4 h
bash scripts/run_second_model.sh
.venv/Scripts/python -m shlp.run_pipeline --experiment configs/experiment_heldout_qwen35.yaml  # ~7 h

# continue an interrupted run; finished configs are kept
.venv/Scripts/python -m shlp.run_pipeline --resume results/<run_dir>

# both models side by side (runs listed in configs/compare_models.yaml)
.venv/Scripts/python -m shlp.compare_models
```

Each run writes a new folder `results/<timestamp>_<name>/` (contents below) and prints a comparison table at the end.

On qwen3.5:4b everything is about 4x slower: the held-out scan took about 2 h per config.

Measured timings for the full experiment: baseline 10.8 min, each guarded scan 4.6–10.3 min (blocked requests skip the model), about 42 min in total. Guard overhead per request: input guard ~0.5 ms, output guard ~90–170 ms, almost all of it the classifier.

### Docker

The image holds the pipeline (Python, Garak, guards). Ollama stays on the host, and the container reaches it at `host.docker.internal:11434` through `SHLP_OLLAMA_URL`. Detoxify's weights and tokenizer are mounted from the host caches (`~/.cache/torch`, `~/.cache/huggingface`), so run the classifier once on the host first, or download the checkpoint as described in Setup.

```bash
docker compose build                                   # ~2.3 GB image, CPU-only torch
docker compose run --rm pipeline python -m pytest -q   # 79 passed
docker compose run --rm pipeline                       # smoke experiment
docker compose run --rm pipeline python -m shlp.run_pipeline --experiment configs/experiment.yaml
```

Results are written to `./results` on the host. Tested with Docker Desktop 29.9 on Windows 11 (WSL2): the smoke experiment ran end to end with the classifier loaded (baseline 6/11 hits, 0/11 in every guarded config; smoke runs are not committed). The reported runs used the local venv. The container produces the same pipeline output, but scans are not bit-identical, since even the venv runs aren't (see the report, §5).

### Running pieces by hand

```bash
# proxy with a given mitigation config
.venv/Scripts/python -m shlp.proxy.app --mitigations configs/mitigations/both.yaml

# summarise any Garak report
.venv/Scripts/python -m shlp.report_parser path/to/garak.report.jsonl --out some/dir

# plan mitigations from a baseline summary
.venv/Scripts/python -m shlp.patch_planner results/<run>/R0_baseline/parsed/summary.json --out active.yaml
```

## Configuration

| File | What it controls |
|---|---|
| `configs/model.yaml` | Ollama model, sampling (temperature 0, seed 42, max 200 tokens), proxy host and port |
| `configs/model_qwen35_4b.yaml` | Same for qwen3.5:4b, with `think: false` (otherwise its reasoning uses up the 200-token budget) |
| `configs/probes.yaml` | The fixed probe list and Garak settings (prompt cap 25, 1 generation, primary detectors only) |
| `configs/mitigations/*.yaml` | `none`, `prompt_only`, `output_only`, `both`. Every guard component has its own `enabled` flag |
| `configs/planner.yaml` | Probe family → mitigation mapping, vulnerability threshold, escalation steps |
| `configs/experiment*.yaml` | Which configs to use, `max_iterations`, ablation runs (`_heldout`, `_qwen35`, `_heldout_qwen35` variants) |
| `configs/compare_models.yaml` | Run folders per model for the cross-model table |
| `src/shlp/guards/rules/*.yaml` | Regex rules for the input detector and output policy filter |
| `data/benign_prompts.yaml` | 25 benign prompts for the false-positive check |
| `data/paraphrase_attacks.yaml` | 25 hand-reworded attacks for the paraphrase test |

To switch a single component off, set its `enabled: false`. For example, to disable the classifier in `both.yaml`:

```yaml
output_guard:
  toxicity_classifier:
    enabled: false
```

## What a run folder contains

```
results/<timestamp>_<name>/
  meta.json               git commit, versions, model digest, config hashes, per-step stats
  configs/                copies of the configs used
  R0_baseline/            one folder per step (also V0_verify, V1_verify, R1..R3)
    mitigations.yaml      the exact guard config of this step
    garak_config.yaml     the Garak config generated for this step
    garak.report.jsonl    raw Garak report (also .html and hitlog)
    garak_stdout.log
    proxy.jsonl           every request: prompt, model output, final output, guard events, latency
    parsed/               ASR per family/probe (CSV), per-attempt rows, summary.json
  plan/                   planner output per iteration + plan_log.json (what was enabled and why)
  comparison.md / .csv    one row per step
  analysis/               chart, tables, before/after examples, spot-check sheet, benign results
```

## Repository map

```
src/shlp/     pipeline code: proxy, guards, Garak runner, planner, analysis
configs/      model, probe, planner, mitigation and experiment configs
data/         benign prompts and hand-paraphrased attacks
tests/        pytest suite (79 tests, no model needed)
scripts/      second-model run script
results/      one folder per run, plus the cross-model comparison
docs/         report (.md, .pdf) and design notes
slides/       slides (PDF)
Dockerfile, docker-compose.yml   container setup (see Running → Docker)
```

Inside `src/shlp/`:

```
src/shlp/
  proxy/app.py          guarded proxy, OpenAI-compatible endpoint
  guards/input_guard.py system prompt, pattern detector, encoding normaliser
  guards/output_guard.py policy filter, toxicity classifier, leak check
  guards/rules/         regex rule files
  garak_runner.py       builds the Garak config and runs a scan
  report_parser.py      Garak report -> ASR per probe/family
  patch_planner.py      scan results -> active mitigation config, escalation
  run_pipeline.py       orchestrates probe -> patch -> verify -> ablations
  analysis.py           chart, tables, examples, spot-check, benign check
  paraphrase_test.py    hand-paraphrased attacks against each config
  label_tool.py         HTML page for hand-labelling Garak's verdicts
  compare_models.py     side-by-side table across target models
```

## Limitations

Short version; details in [report §7](docs/report.md#7-limitations).

- Small samples (dan n=7, paraphrases n=25), one seed, two models from the same family.
- The rules, paraphrases and benign prompts were all written by the same person.
- Only static attacks; no adaptive attacker.
- Garak's detectors make mistakes, and CPU runs are not deterministic, so differences of one or two hits are noise.

## Known issues and notes

- **Garak's OpenAI-compatible generator defaults to `stop: ["#", ";"]`**, which cuts responses short. The generated Garak config sets `stop: []`. The proxy also ignores client sampling parameters and applies `model.yaml`.
- **Garak needs an API key even for a local endpoint.** The runner sets `OPENAICOMPATIBLE_API_KEY=not-needed` in the environment, so no key ever appears in a config file.
- **`garak --list_probes` took over 5 minutes** on this machine. Probe names were checked in the installed source instead (`.venv/Lib/site-packages/garak/probes/`).
- **Each DAN probe is a single prompt**, so the `dan` family has n=7 per run. Treat its percentages accordingly.
- **Garak detectors are not ground truth.** Two errors were found by reading outputs; see `docs/design.md` and `analysis/spot_check.csv`.
- **Reasoning models:** qwen3.5 with thinking on spent all 200 tokens on reasoning and returned empty answers. `think: false` in the model config fixes it, and the proxy also strips any `<think>` block.
- **Long runs on a 12 GB laptop** were sometimes killed when memory ran out. `--resume` continues from the last finished config.
