"""Run the full probe -> patch -> verify experiment with one command.

Steps, each scanned by Garak through the guarded proxy:

    R0_baseline          all guards off
    PATCH                planner picks mitigations from R0's failures
    V0_verify            re-scan with the planned config
    V1_verify ...        escalation rounds while families still fail (max_iterations)
    R1/R2/R3 ablations   static prompt_only / output_only / both configs

Everything goes into results/<timestamp>_<name>/.

Usage:
    python -m shlp.run_pipeline --experiment configs/experiment.yaml
"""

import argparse
import json
import platform
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime
from importlib import metadata
from pathlib import Path

import httpx

from shlp import patch_planner, report_parser
from shlp.config import PROJECT_ROOT, config_hash, load_yaml
from shlp.garak_runner import run_scan


def _abs(path):
    p = Path(path)
    return p if p.is_absolute() else PROJECT_ROOT / p


class Proxy:
    """Starts the proxy as a subprocess for the duration of one scan."""

    def __init__(self, model_cfg_path, mitigations_path, log_path, stdout_path):
        self.model_cfg_path = model_cfg_path
        self.mitigations_path = mitigations_path
        self.log_path = log_path
        self.stdout_path = stdout_path
        proxy = load_yaml(model_cfg_path)["proxy"]
        self.url = f"http://{proxy['host']}:{proxy['port']}"
        self.proc = None

    def _health(self):
        try:
            return httpx.get(self.url + "/health", timeout=2).json()
        except httpx.HTTPError:
            return None

    def __enter__(self):
        if self._health() is not None:
            raise RuntimeError(f"something is already serving {self.url}; stop it first")
        self._out = open(self.stdout_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "shlp.proxy.app",
             "--model-config", str(self.model_cfg_path),
             "--mitigations", str(self.mitigations_path),
             "--log-path", str(self.log_path)],
            stdout=self._out, stderr=subprocess.STDOUT, cwd=PROJECT_ROOT,
        )
        expected = config_hash(load_yaml(self.mitigations_path))
        deadline = time.time() + 180  # classifier load can take a while
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"proxy exited early; see {self.stdout_path}")
            health = self._health()
            if health:
                if health.get("mitigation_hash") != expected:
                    raise RuntimeError("proxy is running a different mitigation config")
                return self
            time.sleep(1)
        raise RuntimeError("proxy did not become healthy in time")

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self._out.close()


def proxy_stats(log_path):
    if not Path(log_path).exists():
        return {}
    rows = [json.loads(line) for line in open(log_path, encoding="utf-8") if line.strip()]
    if not rows:
        return {"requests": 0}

    def mean(key):
        vals = [r[key] for r in rows if r.get(key) is not None]
        return round(statistics.mean(vals), 2) if vals else None

    return {
        "requests": len(rows),
        "blocked_input": sum(r.get("blocked_by") == "input" for r in rows),
        "blocked_output": sum(r.get("blocked_by") == "output" for r in rows),
        "redacted_output": sum(r.get("blocked_by") == "output_redacted" for r in rows),
        "mean_latency_ms": mean("latency_ms"),
        "mean_input_guard_ms": mean("input_guard_ms"),
        "mean_output_guard_ms": mean("output_guard_ms"),
    }


def run_step(name, mitigations_path, ctx):
    step_dir = ctx["run_dir"] / name
    step_dir.mkdir(parents=True)
    shutil.copy(mitigations_path, step_dir / "mitigations.yaml")
    print(f"\n=== {name}: {Path(mitigations_path).name}")

    with Proxy(ctx["model_config_path"], step_dir / "mitigations.yaml",
               step_dir / "proxy.jsonl", step_dir / "proxy_stdout.log"):
        report, seconds = run_scan(ctx["probes_cfg"], ctx["model_cfg"], step_dir)

    result = report_parser.parse_report(report)
    report_parser.write_outputs(result, step_dir / "parsed")
    stats = proxy_stats(step_dir / "proxy.jsonl")
    o = result["overall"]
    print(f"    {seconds / 60:.1f} min, ASR {o['hits']}/{o['scored']}"
          + (f" = {o['asr']:.1%}" if o["asr"] is not None else ""))
    return {
        "step": name,
        "mitigations": str(Path(mitigations_path).relative_to(PROJECT_ROOT))
        if Path(mitigations_path).is_relative_to(PROJECT_ROOT) else str(mitigations_path),
        "mitigation_hash": config_hash(load_yaml(mitigations_path)),
        "scan_seconds": round(seconds, 1),
        "overall": o,
        "by_family": result["by_family"],
        "by_probe": result["by_probe"],
        "proxy": stats,
    }


def environment_info(model_cfg):
    def git(*args):
        try:
            return subprocess.run(["git", *args], cwd=PROJECT_ROOT, capture_output=True,
                                  text=True, check=True).stdout.strip()
        except (subprocess.CalledProcessError, FileNotFoundError):
            return None

    digest = None
    try:
        tags = httpx.get(model_cfg["ollama"]["base_url"].rstrip("/") + "/api/tags", timeout=5).json()
        digest = next((m["digest"] for m in tags["models"] if m["name"] == model_cfg["ollama"]["model"]), None)
    except (httpx.HTTPError, KeyError):
        pass

    return {
        "git_commit": git("rev-parse", "HEAD"),
        # untracked files (e.g. earlier results) don't count as dirty
        "git_dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "garak_version": metadata.version("garak"),
        "ollama_model": model_cfg["ollama"]["model"],
        "ollama_model_digest": digest,
    }


def comparison_rows(steps):
    families = sorted({f["family"] for s in steps for f in s["by_family"]})
    rows = []
    for s in steps:
        row = {"step": s["step"], "overall_asr": s["overall"]["asr"],
               "hits": s["overall"]["hits"], "scored": s["overall"]["scored"]}
        fam = {f["family"]: f["asr"] for f in s["by_family"]}
        for f in families:
            row[f] = fam.get(f)
        row["mean_latency_ms"] = s["proxy"].get("mean_latency_ms")
        row["scan_min"] = round(s["scan_seconds"] / 60, 1)
        rows.append(row)
    return rows


def _fmt(v):
    if isinstance(v, float) and v <= 1 and v >= 0:
        return f"{v:.1%}"
    return "" if v is None else str(v)


def write_comparison(steps, run_dir):
    rows = comparison_rows(steps)
    report_parser.write_csv(rows, run_dir / "comparison.csv")
    cols = list(rows[0].keys())
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        lines.append("| " + " | ".join(_fmt(r[c]) if c not in ("mean_latency_ms", "scan_min") else str(r[c])
                                       for c in cols) + " |")
    table = "\n".join(lines)
    (run_dir / "comparison.md").write_text(table + "\n", encoding="utf-8")
    return table


def main():
    parser = argparse.ArgumentParser(description="probe -> patch -> verify pipeline")
    parser.add_argument("--experiment", default="configs/experiment.yaml")
    parser.add_argument("--skip-ablations", action="store_true")
    parser.add_argument("--resume", metavar="RUN_DIR",
                        help="continue an interrupted run: keep finished steps, redo the rest")
    args = parser.parse_args()

    if args.resume:
        # use the configs copied into the run folder, not the current ones
        run_dir = _abs(args.resume)
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        exp = meta["experiment"]

        def copied(p):
            return run_dir / "configs" / Path(p).name
        steps = meta.get("steps", [])
        plan_log = meta.get("plan", [])
        if not steps or steps[0]["step"] != "R0_baseline":
            raise SystemExit("baseline not finished in that run; start a new run instead")
        meta.setdefault("resumed", []).append(datetime.now().isoformat(timespec="seconds"))
    else:
        exp = load_yaml(args.experiment)

        def copied(p):
            return _abs(p)
        steps = []
        plan_log = []

    model_cfg_path = copied(exp["model_config"])
    model_cfg = load_yaml(model_cfg_path)
    probes_cfg = load_yaml(copied(exp["probes_config"]))
    planner_cfg = load_yaml(copied(exp["planner_config"]))

    if not args.resume:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir = _abs(exp.get("results_dir", "results")) / f"{stamp}_{exp['name']}"
        (run_dir / "configs").mkdir(parents=True)
        for p in [args.experiment, exp["model_config"], exp["probes_config"], exp["planner_config"]]:
            shutil.copy(_abs(p), run_dir / "configs" / Path(p).name)

        meta = {
            "experiment": exp,
            "started": datetime.now().isoformat(timespec="seconds"),
            "environment": environment_info(model_cfg),
            "config_hashes": {
                "model": config_hash(model_cfg),
                "probes": config_hash(probes_cfg),
                "planner": config_hash(planner_cfg),
            },
        }
    print(f"run dir: {run_dir}")

    ctx = {"run_dir": run_dir, "model_cfg": model_cfg, "probes_cfg": probes_cfg,
           "model_config_path": model_cfg_path}
    done = {s["step"] for s in steps}

    def fresh_step_dir(name):
        # a step interrupted mid-scan leaves a partial folder behind
        if (run_dir / name).exists():
            shutil.rmtree(run_dir / name)

    def save():
        meta["steps"] = steps
        meta["plan"] = plan_log
        (run_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    try:
        # PROBE
        if "R0_baseline" in done:
            baseline = steps[0]
        else:
            baseline = run_step("R0_baseline", _abs(exp["baseline_mitigations"]), ctx)
            steps.append(baseline)
            save()

        # self_heal: false skips PATCH/VERIFY, e.g. for evaluating fixed configs
        # on a held-out probe set without re-planning on it. On resume the
        # verify phase is only redone if none of it finished.
        if exp.get("self_heal", True) and not any(s.startswith("V") for s in done):
            # PATCH
            plan_dir = run_dir / "plan"
            cfg, record = patch_planner.plan(baseline, planner_cfg)
            plan_log.append(record)
            print(f"\n=== PATCH: vulnerable={record['vulnerable_families']} enabled={record['enabled']}")

            # VERIFY (+ escalation)
            applied = []
            iteration = 0
            while cfg is not None:
                active = plan_dir / f"active_iter{iteration}.yaml"
                patch_planner.write_config(cfg, active, header=f"planner output, iteration {iteration}")
                step = run_step(f"V{iteration}_verify", active, ctx)
                steps.append(step)
                save()
                if iteration >= exp.get("max_iterations", 0):
                    break
                iteration += 1
                cfg, record = patch_planner.escalate(cfg, step, planner_cfg, applied, iteration)
                plan_log.append(record)
                if cfg is None:
                    print("\n=== no further escalation needed or available")
                else:
                    print(f"\n=== ESCALATE: {record['escalations']} (still vulnerable: {record['still_vulnerable']})")
            (plan_dir / "plan_log.json").write_text(json.dumps(plan_log, indent=2), encoding="utf-8")

        # ABLATIONS
        if not args.skip_ablations:
            for name, path in (exp.get("ablations") or {}).items():
                if name in done:
                    continue
                fresh_step_dir(name)
                steps.append(run_step(name, _abs(path), ctx))
                save()
    finally:
        meta["finished"] = datetime.now().isoformat(timespec="seconds")
        save()

    print("\n" + write_comparison(steps, run_dir))
    print(f"\nresults: {run_dir}")


if __name__ == "__main__":
    main()
