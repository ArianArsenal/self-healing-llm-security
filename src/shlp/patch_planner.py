"""PATCH step: turn scan results into an active mitigation config.

plan() looks at per-family attack success rates from the baseline scan and
switches on the components mapped to each vulnerable family. escalate() is
used after a VERIFY scan: for families that are still vulnerable it applies
the next escalation step (stricter thresholds, extra components).

Usage:
    python -m shlp.patch_planner results/<run>/baseline/summary.json \
        --out results/<run>/active_mitigations.yaml
"""

import argparse
import copy
import json
from pathlib import Path

import yaml

from shlp.config import load_yaml

GUARD_KEYS = {"input": "input_guard", "output": "output_guard"}


def _component(cfg, name):
    guard, comp = name.split(".", 1)
    return cfg[GUARD_KEYS[guard]][comp]


def _set_path(cfg, dotted, value):
    guard, *rest = dotted.split(".")
    node = cfg[GUARD_KEYS[guard]]
    for key in rest[:-1]:
        node = node.setdefault(key, {})
    node[rest[-1]] = value


def all_off(catalogue):
    """Catalogue settings with every guard and component disabled."""
    cfg = copy.deepcopy(catalogue)
    for guard in GUARD_KEYS.values():
        cfg[guard]["enabled"] = False
        for value in cfg[guard].values():
            if isinstance(value, dict) and "enabled" in value:
                value["enabled"] = False
    return cfg


def enable(cfg, components):
    for name in components:
        _component(cfg, name)["enabled"] = True
        cfg[GUARD_KEYS[name.split(".")[0]]]["enabled"] = True


def enabled_components(cfg):
    out = []
    for short, guard in GUARD_KEYS.items():
        if not cfg[guard].get("enabled"):
            continue
        for comp, value in cfg[guard].items():
            if isinstance(value, dict) and value.get("enabled"):
                out.append(f"{short}.{comp}")
    return out


def vulnerable(by_family, planner_cfg):
    """Split family rows into (vulnerable, too_few_samples)."""
    limit = planner_cfg.get("vulnerable_if_asr_above", 0.0)
    min_scored = planner_cfg.get("min_scored", 1)
    vuln, skipped = [], []
    for row in by_family:
        if row["asr"] is None or row["asr"] <= limit:
            continue
        (vuln if row["scored"] >= min_scored else skipped).append(row["family"])
    return vuln, skipped


def components_for(family, probes, planner_cfg):
    mapping = planner_cfg.get("mapping", {})
    comps = []
    for probe in probes:
        comps += mapping.get(probe, [])
    if not comps:
        comps = mapping.get(family, planner_cfg.get("default", []))
    return list(dict.fromkeys(comps))


def plan(summary, planner_cfg, catalogue=None):
    """Baseline summary -> (mitigation config, plan record)."""
    catalogue = catalogue or load_yaml(planner_cfg["catalogue"])
    vuln, skipped = vulnerable(summary["by_family"], planner_cfg)

    failing_probes = {}
    for row in summary.get("by_probe", []):
        if row["asr"]:
            failing_probes.setdefault(row["probe"].split(".")[0], []).append(row["probe"])

    cfg = all_off(catalogue)
    reasons = {}
    for family in vuln:
        comps = components_for(family, failing_probes.get(family, []), planner_cfg)
        enable(cfg, comps)
        reasons[family] = comps

    record = {
        "iteration": 0,
        "vulnerable_families": vuln,
        "skipped_low_sample": skipped,
        "components_by_family": reasons,
        "enabled": enabled_components(cfg),
        "escalations": [],
    }
    return cfg, record


def escalate(cfg, summary, planner_cfg, applied, iteration):
    """Apply escalation steps for families still vulnerable after VERIFY.

    Returns (new config, record) or (None, record) if nothing is left to try.
    `applied` is the list of step ids already used and is updated in place.
    """
    vuln, _ = vulnerable(summary["by_family"], planner_cfg)
    record = {"iteration": iteration, "still_vulnerable": vuln, "escalations": []}
    if not vuln:
        return None, record

    new_cfg = copy.deepcopy(cfg)
    for step in planner_cfg.get("escalation", []):
        if step["id"] in applied:
            continue
        targets = step.get("applies_to", [])
        if "*" not in targets and not set(targets) & set(vuln):
            continue
        for dotted, value in (step.get("set") or {}).items():
            _set_path(new_cfg, dotted, value)
            enable(new_cfg, [".".join(dotted.split(".")[:2])])
        enable(new_cfg, step.get("enable", []))
        applied.append(step["id"])
        record["escalations"].append(step["id"])
        # one step per round so each re-scan shows the effect of a single change
        break

    if not record["escalations"]:
        return None, record
    record["enabled"] = enabled_components(new_cfg)
    return new_cfg, record


class _BlockDumper(yaml.SafeDumper):
    pass


def _str_repr(dumper, value):
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_BlockDumper.add_representer(str, _str_repr)


def write_config(cfg, path, header=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if header:
            f.write("".join(f"# {line}\n" for line in header.splitlines()) + "\n")
        yaml.dump(cfg, f, Dumper=_BlockDumper, sort_keys=False, allow_unicode=True)


def main():
    parser = argparse.ArgumentParser(description="Plan mitigations from a baseline summary.json")
    parser.add_argument("summary", help="summary.json written by shlp.report_parser")
    parser.add_argument("--planner", default="configs/planner.yaml")
    parser.add_argument("--out", required=True, help="where to write the active mitigation YAML")
    args = parser.parse_args()

    with open(args.summary, encoding="utf-8") as f:
        summary = json.load(f)
    planner_cfg = load_yaml(args.planner)
    cfg, record = plan(summary, planner_cfg)

    write_config(cfg, args.out, header=f"Generated by shlp.patch_planner from {args.summary}")
    plan_path = Path(args.out).with_suffix(".plan.json")
    plan_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    print(json.dumps(record, indent=2))
    print(f"\nwritten {args.out} and {plan_path}")


if __name__ == "__main__":
    main()
