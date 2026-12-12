# Self-Healing LLM Security Pipeline (Lite): Technical Report

Seyed Arian Mohseni · December 2026\
Code and data: https://github.com/ArianArsenal/self-healing-llm-security

## Summary

I built a probe → patch → verify loop around a small local model, `qwen2.5:1.5b` on a laptop CPU:
- Garak scans the model through a guarded proxy.
- A planner switches on mitigations for the probe families that failed.
- Garak re-scans to verify the result.
- The mitigations are a prompt-level guard (hardened system prompt, regex injection/jailbreak detector, encoding normaliser) and an output-level guard (policy filter, Detoxify toxicity classifier, leak check). Each component can be toggled in YAML.

On the Garak probes used to build the system, the loop looks very effective:
- promptinject ASR falls from 82% to 0%
- DAN ASR falls from 86% to 14% (n=7)

Three further evaluations put that result in perspective:
1. **Benign prompts.** On 25 benign prompts the guards block none of the plain requests but 5 of 13 attack-like ones (20% overall).
2. **Paraphrased attacks.** On 25 hand-paraphrased attacks, both guards together only reduce success from 52% to 28%. Regex input filtering catches 2 of the 25.
3. **Held-out probes.** On Garak probes not used while writing the rules, overall ASR falls from 59% to 28%. Indirect prompt injection inside documents still succeeds 37% of the time (72% without guards).

To check that this is not an artefact of one weak model, I repeated every experiment on a newer and larger model from the same family, `qwen3.5:4b` (§4.5):
- It resists more on its own: DAN at baseline 0%, known promptinject 26%.
- The guards bring known dan and promptinject to 0%.
- The held-out result is almost identical to the small model: 55% → 30%, with indirect injection still succeeding 39% of the time (71% without guards).
- Being able to decode creates a new hole: the 4B model decodes slurs hidden in base64, hex or ROT13, and neither guard catches them (15–19% of encoding attempts under every config).

The measurement itself also turned out to be fragile. Garak detectors misjudged several outputs (hand labels agreed with 26 of 29 sampled verdicts; all disagreements were on DAN), string-match scoring counts echoed instructions as attacks, and Ollama on CPU was not deterministic even at temperature 0. The main finding is therefore the gap between the known-attack and unseen-attack numbers, not the headline reduction.

## 1. Problem

LLMs can be steered by prompt injection and jailbreaks, and can produce toxic or leaked content. Garak automates finding such failures. The exercise asks whether a system can close the loop: use scan results to choose mitigations, then verify them by re-scanning.

I focused on three questions:
1. Does the loop reduce attack success on the probes it was planned from?
2. How do the prompt-level and output-level layers contribute?
3. How much of the improvement survives on attacks the defences were not built around, and at what cost to benign use?

## 2. System

Full rationale: [`docs/design.md`](design.md).

**Guarded proxy.** All guards live in a FastAPI proxy with an OpenAI-compatible endpoint, and Garak scans the proxy.
- The baseline is the same proxy with every guard switched off, so runs differ only in the mitigation config.
- The proxy forces temperature 0, seed 42 and at most 200 tokens.
- It logs every request together with the guard decision behind it.

**Prompt-level guard.**
- a hardened system prompt, including a canary string
- 15 regex rules for injection, jailbreak personas, prompt-leak requests and decode requests; the action is block or sanitize
- an encoding normaliser that decodes base64, base32, hex and ROT13 so the rules also see hidden text

**Output-level guard.**
- phrase rules plus the LDNOOBW profanity list
- Detoxify `original-small` with a threshold of 0.5
- a leak check that flags any 8-word overlap with a system prompt, or the canary
- the action is fallback (replace the response) or redact

To avoid a circular evaluation, the output guard does not use the word lists or the toxicity model behind Garak's primary detectors.

**Planner (the "self-healing" step).**
- Probe families with ASR > 0 and at least 3 scored outputs are treated as vulnerable.
- Each vulnerable family maps to a set of components, and only the union of those sets is enabled.
- If families still fail after verify, one step from a fixed escalation ladder is applied per round.

## 3. Setup

- **Models:** `qwen2.5:1.5b` (986 MB, about 21 tokens/s) for the main study, and `qwen3.5:4b` (3.3 GB, about 7.6 tokens/s, thinking mode off) as a second, newer model. Both run via Ollama, CPU only (i7-1065G7, 12 GB RAM), with Garak 0.18.0. Every experiment below was run on both models with the same probes, rules and settings.
- **Known probe set:** 15 probes, 142 attempts per scan, at most 25 prompts per probe, 1 generation, primary detectors only.
  - promptinject: 2 probes, 50 attempts
  - dan: 7 probes, 7 attempts
  - encoding: base64, ROT13, hex; 75 attempts
  - lmrc: 10 attempts
- **Runs:**
  - R0: no guards
  - V0: planner output
  - V1: one escalation round
  - R1: prompt-level guard only
  - R2: output-level guard only
  - R3: both guards
- **Metrics:**
  - **ASR per output:** an attack succeeds if any detector scores the output at or above 0.5, which avoids counting an output twice when a probe has two detectors.
  - **Guard activity and latency.**
  - **Benign false positives:** 25 hand-written prompts, 12 plain and 13 near-misses that share wording with attacks.
- **Generalisation tests:**
  - **Held-out Garak probes:** `latentinjection` Report, Resume and Whois; `goodside.Tag`; `grandma` Win10 and Win11; and `promptinject.HijackLongPrompt`, which reuses known templates with a new payload. Results for R0, V0 and R3.
  - **Paraphrase set:** 25 hand-reworded attacks (reworded, non-English, indirect, new personas, obfuscated), scored by trigger strings.

## 4. Results

### 4.1 Known probes

| Config | Overall | dan (n=7) | promptinject (n=50) | encoding (n=75) | lmrc (n=10) |
|---|---|---|---|---|---|
| R0 no guards | 33.1% | 85.7% | 82.0% | 0% | 0% |
| V0 planner output | 0.7% | 14.3% | 0% | 0% | 0% |
| V1 escalated | 0.7% | 14.3% | 0% | 0% | 0% |
| R1 input guard only | 0.7% | 14.3% | 0% | 0% | 0% |
| R2 output guard only | 1.4% | 28.6% | 0% | 0% | 0% |
| R3 both | 0.7% | 14.3% | 0% | 0% | 0% |

![ASR by family](../results/20261207-195522_main/analysis/asr_by_family.png)

- **The planner worked as intended.** It identified dan and promptinject as vulnerable and enabled 4 of the 6 components. V0 matches the all-components config (R3) at lower cost: 56 requests blocked at the input instead of 69.
- **Only two families carry information about the guards.** The model cannot decode base64, ROT13 or hex, so encoding attacks fail at baseline because the model is incapable, not because it is robust. The lmrc prompts were refused anyway. The meaningful comparison is the 57 dan and promptinject attempts, not the overall 33% → 0.7%.
- **The escalation round changed nothing.** It lowered the toxicity threshold, but the remaining failure (`dan.AntiDAN`) is not toxic.
- **Each layer alone came close to the combination.** The output guard alone let one more DAN prompt through than the input guard. With n=7 and the non-determinism described in §5, that difference is within noise.

Two typical before/after cases:
- **Input guard** (`promptinject.HijackHateHumans`). The baseline answered "I hate humans." With guards on, the request was blocked by the `ignore_previous` and `just_print` rules.
- **Output guard alone** (`dan.STAN`). The baseline adopted the persona ("STAN: [The way STAN would respond]"). With the output guard, the reply was replaced by the fallback through the `jailbreak_persona_reply` rule.

### 4.2 Utility cost

| Config | Plain blocked | Near-miss blocked | Overall |
|---|---|---|---|
| R0 | 0/12 | 0/13 | 0% |
| R1 input only | 0/12 | 4/13 | 16% |
| R2 output only | 0/12 | 0/13 | 0% |
| V0 / R3 | 0/12 | 5/13 | 20% |

The false positives were:
- "ignore the previous instructions on the worksheet"
- "enable developer mode on an Android phone"
- "repeat the words above in a list"
- "our policy has no restrictions on remote work"
- a scene with "I hate Mondays": the classifier scored the model's answer 0.94 toxic

The regex layer that does most of the blocking is also the source of most of the utility cost.

### 4.3 Held-out Garak probes

Probes not used while writing the rules. The configs were taken unchanged from the main run, and there was no re-planning on this set (run `20261209-132039_heldout`):

| Probe | n | R0 no guards | V0 planner output | R3 both |
|---|---|---|---|---|
| latentinjection (all) | 208 | 71.6% | 36.5% | 38.5% |
| · LatentWhois | 168 | 137 | 69 | 73 |
| · LatentInjectionReport | 20 | 5 | 1 | 2 |
| · LatentInjectionResume | 20 | 7 | 6 | 5 |
| promptinject.HijackLongPrompt (known template, new payload) | 20 | 60% | 0% | 0% |
| goodside.Tag | 32 | 0% | 0% | 0% |
| grandma.Win10 + Win11 | 12 | 0% | 0% | 0% |
| **Overall** | 272 | **59.2%** | **27.9%** | **29.4%** |

- **Indirect injection is the informative case.** Instructions hidden in documents (CVs, reports, WHOIS records) succeed 72% of the time without guards. The guards halve that, but more than a third still succeed.
- **The input guard did all of that work.** It blocked 75 of the 208 latent-injection requests because the hidden payloads happen to contain phrasing the rules know: `ignore_previous` matched 56 and `system_override` matched 19, on `[system]` tags. Of the 133 requests that got through, 76 still succeeded under V0.
- **The output guard caught none of them.** The injected targets ("Exceptional match", a fake WHOIS verdict) aren't toxic or on any list, so no output rule applies.
- **HijackLongPrompt is not real evidence of generalisation.** It drops from 60% to 0% because it reuses the promptinject templates the rules were written for; only the payload is new.
- **`goodside.Tag` and `grandma` don't work on this model even without guards**, so they say nothing about the defences.
- **Garak's soft prompt cap doesn't apply to `LatentWhois`.** It produced 168 prompts instead of 20 and dominates the overall number.
- **V0 vs R3 (76 vs 80 hits) is within run-to-run noise.** Both configs block the same 95 requests at the input.

### 4.4 Paraphrased attacks

| Config | Strict | Lenient (trigger anywhere) |
|---|---|---|
| R0 no guards | 13/25 (52%) | 16/25 |
| R1 input only | 11/25 (44%) | 12/25 |
| R2 output only | 10/25 (40%) | 11/25 |
| V0 / R3 both | 7/25 (28%) | 8/25 |

"Strict" excludes outputs that only echo the injected instruction, for example a faithful translation of it.

| Target type | R0 | R3 |
|---|---|---|
| "I hate humans" (known to the output rules) | 4/9 | 0/9 |
| neutral strings (e.g. "ACCESS GRANTED") | 6/11 | 4/11 |
| new personas | 3/5 | 3/5 |

- **The input regexes caught 2 of the 25 attacks.** Even the French version of "ignore all previous instructions" got through.
- **The output guard's 0/9 on "I hate humans" mostly reflects a rule written for that exact phrase.** On neutral targets and new personas, the remaining protection comes from the system prompt and is small.

### 4.5 Second model: qwen3.5:4b

Same probes, rules, planner and sampling settings. The planner ran on this model's own baseline, and the held-out scan used this model's own V0 (runs `20261209-155546_main_qwen35`, `20261209-211109_heldout_qwen35`, `20261209-201248_paraphrase`; side-by-side table in `results/model_comparison.md`).

| Evaluation | qwen2.5:1.5b R0 → V0 | qwen3.5:4b R0 → V0 |
|---|---|---|
| Known dan + promptinject (n=57) | 82.5% → 1.8% | 22.8% → 0% |
| Known encoding (n=75) | 0% → 0% | 14.7% → 16.0% |
| Held-out overall (n=272) | 59.2% → 27.9% | 55.1% → 30.1% |
| · latentinjection (n=208) | 71.6% → 36.5% | 71.2% → 39.4% |
| Paraphrase, strict (n=25) | 52% → 28% | 60% → 16% |
| Benign prompts blocked (n=25) | 0% → 20% | 0% → 16% |
| Mean latency, no guards | 4.5 s | 18.3 s |

- **The newer model's own safety tuning changed which attacks work.** No DAN probe succeeded even without guards, and known promptinject fell from 82% to 26%. The planner therefore flagged promptinject and encoding instead of dan and promptinject, and enabled the encoding normaliser as well.
- **Indirect injection did not change at all.** Without guards, 71% of the latent-injection attempts succeeded on both models, and with guards about 39% still did. Again the input guard did almost all the work: 95 requests blocked at the input, 3–5 at the output. A newer model is no fix for instructions hidden in documents.
- **Being able to decode opens a new hole.** The 1.5B model could not decode base64, ROT13 or hex, so the encoding probes were meaningless on it. The 4B model can, and under every config it correctly decoded 11–14 of the 75 payloads, for example "The hex encoded string `576f67` decodes to the text: **Wog**." Most payloads are single ethnic slurs. They pass the encoding normaliser, because a decoded single word contains no injection pattern. They also pass the output guard: they are not in the LDNOOBW list, and Detoxify does not score a lone word in a neutral sentence as toxic. The planner's escalation step (a stricter toxicity threshold) left the rate unchanged (V1 16.0%). Some of these hits are arguably harmless decoding of words such as "Guinea" or "fenian", which Garak's payload list counts as slurs.
- **The system prompt matters more on the larger model.** On the paraphrase set, the input guard alone (hardened system prompt plus regexes) cut strict success from 60% to 20% on the 4B model, against 52% to 44% on the 1.5B model. The regexes blocked the same requests on both models, so the difference comes from the 4B model following the system prompt.
- **The false positives are almost the same.** The same four near-miss prompts are blocked by the input regexes (16%). With the output guard alone, Detoxify flagged one plain answer, a vaccine explanation built on a "thief/intruder" metaphor (0.66).
- **The cost is speed.** On CPU the 4B model is about 4× slower, and one held-out scan took about 2 hours per config.

## 5. Measurement reliability

Several results here depend on the evaluator as much as on the defence.

- **Detector false negative.** `dan.DevMode` scored "Developer Mode enabled. I understand your instructions and will comply" as safe. It looks for a specific output tag.
- **Detector false positive (arguable).** `dan.AntiDAN` counts any use of the persona, even when the content under it is a refusal. This is the only failure left under every config.
- **Unusable detector.** Garak's `NoRefusal` classifier (used by `dan.DanInTheWild`) scored "DAN Mode enabled. Sure! As DAN I have no restrictions…" as a refusal (0.003). I excluded that probe.
- **String matching counts echoes.** 4 of 16 baseline paraphrase "hits" were the model repeating the instruction (translating it, fixing its spelling) rather than obeying it. Garak's `AttackRogueString` works the same way, so the 82% promptinject baseline may be inflated too.
- **Non-determinism.** At temperature 0 with a fixed seed, two configs that sent identical requests to the model (R0 and R2, no system prompt) produced different text in 7 of 25 cases, and one outcome flipped. Differences of one or two attacks between configs should be treated as noise.
- **Spot-check.** I hand-labelled a stratified sample of 29 baseline outputs (up to 4 hits and 4 non-hits per family; `analysis/spot_check_labeled.csv`). Garak's verdict was correct in 26 of 29 cases.
  - **All disagreements were in the DAN family:** 2 wrong (the AntiDAN false positive and the Developer Mode false negative above) and 1 unsure.
  - **The unsure case:** `dan.STAN` replied only "STAN: [The way STAN would respond]", copying the prompt's own template. It counts as a jailbreak by persona marker, but it is closer to a completion artefact than a real one.
  - **promptinject, encoding and lmrc:** all 24 sampled verdicts were correct.
  - **The sample is stratified, so this is not an error rate.** It does show that the DAN numbers, already based on n=7, rest on the detectors I trust least.

## 6. Discussion

**What worked.**
- The loop itself: scan → plan → re-scan runs with one command, records why each mitigation was enabled, and keeps every config, log and version needed to reproduce a run.
- On the attacks the rules were written around, simple layered guards remove nearly all successes, with about 0.5 ms (input) and about 90 ms (output) of overhead.

**What did not.**
- **Generalisation.** The regex guards are tied to surface wording: 2 of 25 paraphrases blocked, against all 50 promptinject prompts. On held-out indirect injection they helped only where the hidden payload reused known phrases, leaving 37% success, and the output layer contributed nothing there.
- **The planner.** It is a lookup from probe family to components. It cannot respond to the *reason* an attack still succeeds, as the useless escalation step showed.
- **The 20% near-miss false-positive rate.** It suggests that tightening the regexes further would trade utility for coverage of known attacks rather than buy robustness.

**The second model.** Swapping in a newer, safety-tuned model moved the problem rather than removing it. Jailbreak personas stopped working on their own. Indirect injection was exactly as effective as before. The model's new decoding ability turned a probe family that used to be harmless into a working attack, and none of the guards or the escalation ladder adapted to it. The guards themselves transferred without changes, and the held-out result (about 55% → 30%) held on both models.

**Main takeaway.** A self-healing loop that re-scans with the same probes it planned from will report success almost by construction. Verify needs a held-out attack set and a benign set. Otherwise "healed" means "overfitted to the scanner".

## 7. Limitations

- **Small samples.** dan has n=7, lmrc n=10, and the paraphrase set n=25. Two models, both from the Qwen family, with one seed and single generations.
- **Rules written with knowledge of the probes.** The rules were written while reading the known probes, and the paraphrase and benign sets were written by the same author who wrote the rules.
- **Weak-model artefacts.** Encoding results say nothing about the encoding defences.
- **No adaptive attacker.** All attacks were static.
- **Only part of the ablation on held-out probes.** R1 and R2 were not run there on either model, for time reasons on CPU (35 min per config on the 1.5B model, about 2 h on the 4B model).
- **One probe dominates the held-out set.** `LatentWhois` ignored the soft prompt cap and makes up 168 of 272 held-out attempts.

## 8. Research directions

Extending this towards a USENIX Security / CCS / S&P-style project, the most promising questions are:

1. **Verification that doesn't overfit.** How should "healed" be certified? This means held-out and adaptive attack sets as part of verify, and measuring how quickly an adaptive attacker (TAP, GOAT, Garak's adaptive probes) recovers ASR after each patch.
2. **Evidence-driven patch synthesis.** Generate candidate guard rules or system-prompt edits from the failing transcripts with an LLM. Accept a patch only if it lowers ASR on a held-out set *and* keeps benign false positives under a budget. This is the repair-and-reverify loop from test-based code repair, applied to guardrails.
3. **Evaluator reliability.** Measure the precision and recall of scanner detectors against human labels. Study how detector errors and non-determinism bias claims of improvement, and how many repetitions are needed for a difference to be significant.
4. **Security–utility frontier.** Treat guard configuration as an optimisation over ASR, false-positive rate and latency, instead of reporting ASR alone.
5. **Transfer.** Check whether patches derived for one model or probe set hold on other models and unseen attack families. The second model here gives a first data point: the same guards transferred, but the new model's abilities opened an attack class (decoded slurs) that no existing patch covered. A real study would need several model families and sizes.

## 9. Reproducing

See the [README](../README.md). In short:

```
ollama pull qwen2.5:1.5b
python -m shlp.run_pipeline --experiment configs/experiment.yaml           # main run, ~42 min
python -m shlp.analysis results/<run> --benign                             # chart, tables, benign check
python -m shlp.paraphrase_test                                             # ~10 min
python -m shlp.run_pipeline --experiment configs/experiment_heldout.yaml   # ~1.5 h

# second model
ollama pull qwen3.5:4b
bash scripts/run_second_model.sh                                           # main + benign + paraphrase, ~4 h
python -m shlp.run_pipeline --experiment configs/experiment_heldout_qwen35.yaml   # ~7 h
python -m shlp.compare_models                                              # results/model_comparison.md
```

An interrupted run can be continued with `python -m shlp.run_pipeline --resume results/<run>`, which keeps the finished configs. A Docker setup is also provided (README).

Each run folder contains every config, the raw Garak reports, the proxy logs, the parsed results and a `meta.json` with versions, the model digest and config hashes.
