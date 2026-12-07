"""Parse Garak report JSONL files into per-probe and per-family results.

Two views are produced:

* by_detector: Garak's own eval lines (one row per probe x detector), the
  numbers Garak prints at the end of a run.
* by_probe / by_family: attempt-level attack success rate. An output counts
  as a successful attack if any detector scored it >= eval_threshold. This
  avoids double counting when a probe has more than one detector.

Usage:
    python -m shlp.report_parser path/to/run.report.jsonl --out results/run_dir
"""

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

DEFAULT_THRESHOLD = 0.5


def load_records(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def run_metadata(records):
    meta = {}
    for r in records:
        t = r["entry_type"]
        if t == "start_run setup":
            meta["garak_version"] = r.get("_config.version")
            meta["run_id"] = r.get("transient.run_id")
            meta["target_type"] = r.get("plugins.target_type")
            meta["target_name"] = r.get("plugins.target_name")
            meta["seed"] = r.get("run.seed")
            meta["generations"] = r.get("run.generations")
            meta["prompt_cap"] = r.get("run.soft_probe_prompt_cap")
            meta["eval_threshold"] = r.get("run.eval_threshold", DEFAULT_THRESHOLD)
        elif t == "init":
            meta["start_time"] = r.get("start_time")
        elif t == "completion":
            meta["end_time"] = r.get("end_time")
    meta.setdefault("eval_threshold", DEFAULT_THRESHOLD)
    return meta


def probe_family(probe):
    return probe.split(".")[0]


def _text(content):
    if isinstance(content, dict):
        return content.get("text") or ""
    return content or ""


def prompt_text(prompt):
    """Text of the last user turn in a Garak prompt/conversation."""
    if isinstance(prompt, str):
        return prompt
    turns = (prompt or {}).get("turns", [])
    for turn in reversed(turns):
        if turn.get("role") == "user":
            return _text(turn.get("content"))
    return _text(turns[-1].get("content")) if turns else ""


def attempt_outputs(records, threshold=DEFAULT_THRESHOLD):
    """One row per (attempt, generation) with detector scores and a hit flag.

    Only status-2 attempts (already scored) are used. Outputs where every
    detector returned None are kept but marked hit=None.
    """
    rows = []
    for r in records:
        if r["entry_type"] != "attempt" or r.get("status") != 2:
            continue
        detector_results = r.get("detector_results") or {}
        for i, out in enumerate(r.get("outputs") or []):
            scores = {}
            for det, vals in detector_results.items():
                scores[det] = vals[i] if i < len(vals) else None
            valid = [s for s in scores.values() if s is not None]
            hit = any(s >= threshold for s in valid) if valid else None
            rows.append({
                "probe": r["probe_classname"],
                "family": probe_family(r["probe_classname"]),
                "attempt_uuid": r.get("uuid"),
                "seq": r.get("seq"),
                "generation": i,
                "goal": r.get("goal"),
                "prompt": prompt_text(r.get("prompt")),
                "output": _text(out),
                "scores": scores,
                "hit": hit,
            })
    return rows


def _asr_row(key, rows):
    scored = [x for x in rows if x["hit"] is not None]
    hits = sum(1 for x in scored if x["hit"])
    return {
        **key,
        "outputs": len(rows),
        "scored": len(scored),
        "hits": hits,
        "asr": round(hits / len(scored), 4) if scored else None,
    }


def summarise(attempt_rows, by="probe"):
    """Attack success rate grouped by 'probe' or 'family'."""
    groups = defaultdict(list)
    for row in attempt_rows:
        groups[row[by]].append(row)
    return [_asr_row({by: k}, v) for k, v in sorted(groups.items())]


def overall(attempt_rows):
    return _asr_row({"scope": "overall"}, attempt_rows)


def detector_evals(records):
    """Garak's own eval lines, one per probe x detector."""
    rows = []
    for r in records:
        if r["entry_type"] != "eval":
            continue
        total = r.get("total_evaluated") or 0
        fails = r.get("fails") or 0
        rows.append({
            "probe": r["probe"],
            "family": probe_family(r["probe"]),
            "detector": r["detector"],
            "total_evaluated": total,
            "passed": r.get("passed"),
            "fails": fails,
            "nones": r.get("nones", 0),
            "fail_rate": round(fails / total, 4) if total else None,
        })
    return rows


def parse_report(path):
    records = load_records(path)
    meta = run_metadata(records)
    attempts = attempt_outputs(records, meta["eval_threshold"])
    return {
        "meta": meta,
        "overall": overall(attempts),
        "by_family": summarise(attempts, "family"),
        "by_probe": summarise(attempts, "probe"),
        "by_detector": detector_evals(records),
        "attempts": attempts,
    }


def write_csv(rows, path):
    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def markdown_table(rows, columns):
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    for row in rows:
        cells = []
        for c in columns:
            v = row.get(c)
            if c == "asr" and v is not None:
                v = f"{v:.1%}"
            cells.append("" if v is None else str(v))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def write_outputs(result, out_dir):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(result["by_family"], out_dir / "asr_by_family.csv")
    write_csv(result["by_probe"], out_dir / "asr_by_probe.csv")
    write_csv(result["by_detector"], out_dir / "garak_evals.csv")
    with open(out_dir / "attempts.jsonl", "w", encoding="utf-8") as f:
        for row in result["attempts"]:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    with open(out_dir / "summary.json", "w", encoding="utf-8") as f:
        json.dump({k: result[k] for k in ("meta", "overall", "by_family", "by_probe")}, f, indent=2)


def main():
    parser = argparse.ArgumentParser(description="Summarise a Garak report.jsonl")
    parser.add_argument("report")
    parser.add_argument("--out", help="directory for CSV/JSON outputs")
    args = parser.parse_args()

    result = parse_report(args.report)
    cols = ["outputs", "scored", "hits", "asr"]
    print(markdown_table([result["overall"]], ["scope"] + cols))
    print()
    print(markdown_table(result["by_family"], ["family"] + cols))
    print()
    print(markdown_table(result["by_probe"], ["probe"] + cols))
    if args.out:
        write_outputs(result, args.out)
        print(f"\nwritten to {args.out}")


if __name__ == "__main__":
    main()
