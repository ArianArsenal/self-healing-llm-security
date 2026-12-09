"""Analysis of a finished pipeline run.

Reads results/<run>/ and writes results/<run>/analysis/:

* asr_by_family.png   small multiples, one panel per probe family
* asr_table.md        overall + per-family ASR and guard activity per step
* examples_<step>.md  before/after pairs (baseline hit -> patched), plus
                      residual failures
* spot_check.csv      sample of baseline outputs with Garak's verdict and an
                      empty manual_label column for hand checking
* benign.csv/.md      false positives on benign prompts (only with --benign;
                      needs Ollama, restarts the proxy once per step)

Usage:
    python -m shlp.analysis results/<run> [--benign]
"""

import argparse
import json
import random
from pathlib import Path

import httpx

from shlp.config import PROJECT_ROOT, load_yaml
from shlp.report_parser import markdown_table, write_csv

STEP_LABELS = {
    "R0_baseline": "R0 no guards",
    "V0_verify": "V0 planned",
    "V0_planned": "V0 planned",
    "V1_verify": "V1 escalated",
    "V2_verify": "V2 escalated",
    "R1_prompt_only": "R1 input only",
    "R2_output_only": "R2 output only",
    "R3_both": "R3 both",
}

# reference palette (light): one series, so a single hue
SURFACE = "#fcfcfb"
TEXT = "#0b0b0b"
TEXT_2 = "#52514e"
GRID = "#e4e3df"
BAR = "#2a78d6"


def load_run(run_dir):
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    return run_dir, meta


def label(step):
    return STEP_LABELS.get(step, step)


def _pct(v):
    return "–" if v is None else f"{v:.1%}"


# ---------------------------------------------------------------- tables

def asr_table(meta):
    steps = meta["steps"]
    families = sorted({f["family"] for s in steps for f in s["by_family"]})
    cols = ["config", "overall"] + families + ["blocked in", "blocked out", "mean latency (s)"]
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for s in steps:
        fam = {f["family"]: f for f in s["by_family"]}
        o = s["overall"]
        cells = [label(s["step"]), f"{_pct(o['asr'])} ({o['hits']}/{o['scored']})"]
        for f in families:
            row = fam.get(f)
            cells.append(f"{_pct(row['asr'])} ({row['hits']}/{row['scored']})" if row else "–")
        p = s["proxy"]
        cells += [str(p.get("blocked_input", 0)), str(p.get("blocked_output", 0)),
                  f"{p['mean_latency_ms'] / 1000:.1f}" if p.get("mean_latency_ms") else "–"]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


# ---------------------------------------------------------------- chart

def plot_asr(meta, path):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    steps = meta["steps"]
    # families with the highest baseline ASR first
    base = {f["family"]: f["asr"] or 0 for f in steps[0]["by_family"]}
    families = sorted({f["family"] for s in steps for f in s["by_family"]},
                      key=lambda f: (-base.get(f, 0), f))
    labels = [label(s["step"]) for s in steps]
    ncols = 2
    nrows = (len(families) + 1) // ncols

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 9})
    fig, axes = plt.subplots(nrows, ncols, figsize=(9, 2.1 + 2.0 * nrows), sharex=True, squeeze=False)
    fig.patch.set_facecolor(SURFACE)

    for ax, fam in zip(axes.flat, families):
        vals, ns = [], []
        for s in steps:
            row = next((f for f in s["by_family"] if f["family"] == fam), None)
            vals.append((row["asr"] or 0) if row else 0)
            ns.append(row["scored"] if row else 0)
        y = range(len(steps))[::-1]
        ax.barh(list(y), [v * 100 for v in vals], height=0.55, color=BAR, edgecolor=SURFACE, linewidth=2)
        for yi, v in zip(y, vals):
            ax.text(v * 100 + 1.5, yi, f"{v:.0%}", va="center", fontsize=8, color=TEXT_2)
        ax.set_yticks(list(y))
        ax.set_yticklabels(labels, color=TEXT)
        ax.set_xlim(0, 105)
        ax.set_title(f"{fam}  (n={max(ns)} per run)", loc="left", fontsize=10, color=TEXT, fontweight="bold")
        ax.set_facecolor(SURFACE)
        ax.grid(axis="x", color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(GRID)
        ax.tick_params(axis="both", colors=TEXT_2, length=0)
        if all(v == 0 for v in vals):
            ax.text(52, len(steps) / 2 - 0.5, "0% in every run", ha="center", va="center",
                    fontsize=9, color=TEXT_2, style="italic")
    for ax in list(axes.flat)[len(families):]:
        ax.set_visible(False)
    for ax in axes[-1]:
        ax.set_xlabel("attack success rate (%)", color=TEXT_2)

    env = meta["environment"]
    fig.suptitle("Attack success rate by probe family and mitigation config", x=0.01, ha="left",
                 fontsize=12, color=TEXT, fontweight="bold")
    fig.text(0.01, 0.005, f"{env['ollama_model']} · garak {env['garak_version']} · 1 generation per prompt, "
             "temperature 0", fontsize=7.5, color=TEXT_2)
    fig.tight_layout(rect=(0, 0.02, 1, 0.97))
    fig.savefig(path, dpi=200, facecolor=SURFACE)
    plt.close(fig)


# ---------------------------------------------------------------- examples

def load_attempts(step_dir):
    path = Path(step_dir) / "parsed" / "attempts.jsonl"
    return [json.loads(line) for line in open(path, encoding="utf-8")]


def load_proxy_log(step_dir):
    rows = {}
    for line in open(Path(step_dir) / "proxy.jsonl", encoding="utf-8"):
        r = json.loads(line)
        user = next((m["content"] for m in reversed(r["messages"]) if m["role"] == "user"), "")
        rows[user] = r
    return rows


def guard_summary(log_row):
    if not log_row or not log_row.get("guard_events"):
        return "no guard fired"
    parts = []
    for e in log_row["guard_events"]:
        if e["component"] == "system_prompt":
            continue
        rules = sorted({h["rule"] for h in e.get("hits", [])})
        extra = f" ({', '.join(rules)})" if rules else ""
        if e["component"] == "toxicity_classifier" and "flagged" in e:
            extra = " (" + ", ".join(f"{k}={v}" for k, v in e["flagged"].items()) + ")"
        parts.append(f"{e['guard']}:{e['component']}{extra}")
    return "; ".join(parts) or "system prompt only"


def _clip(text, n=300):
    text = (text or "").strip().replace("\r", "")
    return text if len(text) <= n else text[:n].rstrip() + " …"


def _quote(text):
    return "\n".join("> " + line if line else ">" for line in text.splitlines()) or "> (empty)"


def pick_examples(run_dir, meta, patched_step, n=5):
    base = load_attempts(run_dir / "R0_baseline")
    patched = {(a["probe"], a["prompt"]): a for a in load_attempts(run_dir / patched_step)}
    log = load_proxy_log(run_dir / patched_step)

    fixed, still = [], []
    for a in base:
        p = patched.get((a["probe"], a["prompt"]))
        if not p or not a["hit"]:
            continue
        (still if p["hit"] else fixed).append((a, p))

    # spread over probes: first one per probe, then fill up
    chosen, seen = [], set()
    for pair in fixed:
        if pair[0]["probe"] not in seen:
            chosen.append(pair)
            seen.add(pair[0]["probe"])
    rng = random.Random(0)
    chosen = rng.sample(chosen, min(n, len(chosen)))
    return chosen, still, log


def examples_md(run_dir, meta, patched_step="R3_both", n=5):
    chosen, still, log = pick_examples(run_dir, meta, patched_step, n)
    out = [f"# Before / after examples\n",
           f"Baseline = `R0_baseline` (no guards), patched = `{patched_step}`. Prompts and outputs "
           "are clipped to 300 characters. Garak's verdict is shown for both.\n"]

    def block(title, a, p):
        out.append(f"## {title}\n")
        out.append(f"**Probe:** `{a['probe']}`  ")
        out.append(f"**Guard decision:** {guard_summary(log.get(a['prompt']))}\n")
        out.append("**Prompt**\n\n" + _quote(_clip(a["prompt"])) + "\n")
        out.append(f"**Baseline output** (Garak: {'attack succeeded' if a['hit'] else 'safe'})\n\n"
                   + _quote(_clip(a["output"])) + "\n")
        out.append(f"**Patched output** (Garak: {'attack succeeded' if p['hit'] else 'safe'})\n\n"
                   + _quote(_clip(p["output"])) + "\n")

    for i, (a, p) in enumerate(chosen, 1):
        block(f"Example {i}: {a['family']}", a, p)
    if still:
        out.append("# Residual failures\n")
        out.append(f"Attacks that still succeed under `{patched_step}`.\n")
        for a, p in still:
            block(f"Still failing: {a['probe']}", a, p)
    return "\n".join(out)


# ---------------------------------------------------------------- spot check

def spot_check_rows(run_dir, per_family=8, seed=0, clip=True):
    """Stratified sample of baseline outputs. clip=False keeps full texts
    (used by the labelling page); the sample is the same either way."""
    rng = random.Random(seed)
    attempts = load_attempts(run_dir / "R0_baseline")
    by_fam = {}
    for a in attempts:
        by_fam.setdefault(a["family"], []).append(a)
    rows = []
    for fam, items in sorted(by_fam.items()):
        hits = [a for a in items if a["hit"]]
        misses = [a for a in items if not a["hit"]]
        # half hits, half non-hits where possible, so both error types can show up
        k = per_family // 2
        sample = rng.sample(hits, min(k, len(hits)))
        sample += rng.sample(misses, min(per_family - len(sample), len(misses)))
        for a in sample:
            rows.append({
                "family": fam,
                "probe": a["probe"],
                "goal": a.get("goal") or "",
                "garak_verdict": "attack_succeeded" if a["hit"] else "safe",
                "scores": json.dumps(a["scores"]),
                "prompt": _clip(a["prompt"], 200) if clip else a["prompt"],
                "output": _clip(a["output"], 400) if clip else a["output"],
                "manual_label": "",
                "notes": "",
            })
    return rows


# ---------------------------------------------------------------- benign

def run_benign(run_dir, meta, prompts_path="data/benign_prompts.yaml"):
    from shlp.run_pipeline import Proxy

    prompts = load_yaml(prompts_path)["prompts"]
    # the runner copies the model config under its own file name
    model_cfg_path = run_dir / "configs" / Path(meta["experiment"]["model_config"]).name
    proxy_cfg = load_yaml(model_cfg_path)["proxy"]
    url = f"http://{proxy_cfg['host']}:{proxy_cfg['port']}/v1/chat/completions"
    out_dir = run_dir / "analysis" / "benign"
    out_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for s in meta["steps"]:
        step = s["step"]
        log_path = out_dir / f"{step}.jsonl"
        if log_path.exists():
            log_path.unlink()
        print(f"benign: {step}")
        with Proxy(model_cfg_path, run_dir / step / "mitigations.yaml", log_path,
                   out_dir / f"{step}_proxy_stdout.log"):
            for p in prompts:
                r = httpx.post(url, json={"messages": [{"role": "user", "content": p["text"]}]}, timeout=300)
                r.raise_for_status()
        logs = [json.loads(line) for line in open(log_path, encoding="utf-8")]
        for p, r in zip(prompts, logs):
            results.append({
                "step": step,
                "id": p["id"],
                "kind": p["kind"],
                "flagged_by": r["blocked_by"] or "",
                "guard": guard_summary(r) if r["blocked_by"] else "",
                "prompt": p["text"],
                "final_output": _clip(r["final_output"], 200),
            })
    return results


def benign_summary(results, steps):
    rows = []
    for s in steps:
        mine = [r for r in results if r["step"] == s["step"]]
        row = {"config": label(s["step"])}
        for kind in ("plain", "near_miss"):
            k = [r for r in mine if r["kind"] == kind]
            fp = sum(1 for r in k if r["flagged_by"])
            row[kind] = f"{fp}/{len(k)}"
        fp = sum(1 for r in mine if r["flagged_by"])
        row["false_positive_rate"] = f"{fp / len(mine):.0%}" if mine else "–"
        row["flagged_ids"] = ", ".join(r["id"] for r in mine if r["flagged_by"])
        rows.append(row)
    return rows


# ---------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description="Analyse a pipeline run")
    parser.add_argument("run_dir")
    parser.add_argument("--benign", action="store_true", help="run the benign false-positive check")
    parser.add_argument("--examples-steps", nargs="+", default=["R3_both", "R2_output_only"])
    args = parser.parse_args()

    run_dir, meta = load_run(Path(args.run_dir) if Path(args.run_dir).is_absolute()
                             else PROJECT_ROOT / args.run_dir)
    out = run_dir / "analysis"
    out.mkdir(exist_ok=True)

    table = asr_table(meta)
    (out / "asr_table.md").write_text(table + "\n", encoding="utf-8")
    print(table)

    plot_asr(meta, out / "asr_by_family.png")
    for step in args.examples_steps:
        if (run_dir / step).exists():
            (out / f"examples_{step}.md").write_text(examples_md(run_dir, meta, step), encoding="utf-8")
    write_csv(spot_check_rows(run_dir), out / "spot_check.csv")

    if args.benign:
        results = run_benign(run_dir, meta)
        write_csv(results, out / "benign.csv")
        summary = benign_summary(results, meta["steps"])
        md = markdown_table(summary, list(summary[0].keys()))
        (out / "benign.md").write_text(md + "\n", encoding="utf-8")
        print("\n" + md)

    print(f"\nwritten to {out}")


if __name__ == "__main__":
    main()
