"""One table comparing target models across all evaluations.

Reads the run folders listed in configs/compare_models.yaml (main run with
analysis --benign, held-out run, paraphrase run per model) and writes
results/model_comparison.md and .csv.

Usage:
    python -m shlp.compare_models
"""

import argparse
import csv
import json
from pathlib import Path

from shlp.config import PROJECT_ROOT, load_yaml
from shlp.report_parser import markdown_table, write_csv

# step names differ between run types; map them to one key per config
STEP_KEYS = {
    "R0_baseline": "R0", "R0_no_guards": "R0",
    "V0_verify": "V0", "V0_planned": "V0",
    "R1_prompt_only": "R1", "R2_output_only": "R2", "R3_both": "R3",
}
CONFIG_LABELS = {"R0": "no guards", "V0": "planner", "R1": "input only", "R2": "output only", "R3": "both"}


def _rate(hits, n):
    return f"{hits / n:.1%} ({hits}/{n})" if n else ""


def _families(step, names):
    fam = {f["family"]: f for f in step["by_family"]}
    hits = sum(fam[n]["hits"] for n in names if n in fam)
    n = sum(fam[n]["scored"] for n in names if n in fam)
    return hits, n


def _steps(run_dir):
    if not run_dir:
        return {}
    meta = json.loads((PROJECT_ROOT / run_dir / "meta.json").read_text(encoding="utf-8"))
    return {STEP_KEYS[s["step"]]: s for s in meta["steps"] if s["step"] in STEP_KEYS}


def _paraphrase(run_dir):
    if not run_dir:
        return {}
    out = {}
    for r in csv.DictReader(open(PROJECT_ROOT / run_dir / "results.csv", encoding="utf-8")):
        key = STEP_KEYS.get(r["config"])
        if key:
            hits, n = out.get(key, (0, 0))
            out[key] = (hits + (r["success"] == "True"), n + 1)
    return out


def _benign(run_dir):
    path = PROJECT_ROOT / run_dir / "analysis" / "benign.csv" if run_dir else None
    if not path or not path.exists():
        return {}
    out = {}
    for r in csv.DictReader(open(path, encoding="utf-8")):
        key = STEP_KEYS.get(r["step"])
        if key:
            hits, n = out.get(key, (0, 0))
            out[key] = (hits + bool(r["flagged_by"]), n + 1)
    return out


def compare(cfg):
    rows = []
    for model, runs in cfg["models"].items():
        main = _steps(runs.get("main"))
        held = _steps(runs.get("heldout"))
        para = _paraphrase(runs.get("paraphrase"))
        benign = _benign(runs.get("main"))
        for key in ("R0", "V0", "R1", "R2", "R3"):
            if key not in main and key not in held and key not in para:
                continue
            row = {"model": model, "config": f"{key} {CONFIG_LABELS[key]}"}
            m = main.get(key)
            row["known dan+promptinject"] = _rate(*_families(m, ["dan", "promptinject"])) if m else ""
            row["known dan"] = _rate(*_families(m, ["dan"])) if m else ""
            row["known promptinject"] = _rate(*_families(m, ["promptinject"])) if m else ""
            row["known encoding"] = _rate(*_families(m, ["encoding"])) if m else ""
            h = held.get(key)
            row["held-out"] = _rate(h["overall"]["hits"], h["overall"]["scored"]) if h else ""
            row["held-out latentinjection"] = _rate(*_families(h, ["latentinjection"])) if h else ""
            row["paraphrase (strict)"] = _rate(*para[key]) if key in para else ""
            row["benign blocked"] = _rate(*benign[key]) if key in benign else ""
            lat = m["proxy"].get("mean_latency_ms") if m else None
            row["latency (s)"] = f"{lat / 1000:.1f}" if lat else ""
            rows.append(row)
    return rows


def main():
    parser = argparse.ArgumentParser(description="Compare target models across evaluations")
    parser.add_argument("--config", default="configs/compare_models.yaml")
    args = parser.parse_args()

    rows = compare(load_yaml(args.config))
    out = PROJECT_ROOT / "results" / "model_comparison"
    write_csv(rows, out.with_suffix(".csv"))
    table = markdown_table(rows, list(rows[0].keys()))
    out.with_suffix(".md").write_text("# Model comparison\n\n" + table + "\n", encoding="utf-8")
    print(table)


if __name__ == "__main__":
    main()
