"""Build a Garak config from our YAML files and run a scan against the proxy."""

import os
import subprocess
import sys
import time
from pathlib import Path

import yaml

API_KEY_ENV = "OPENAICOMPATIBLE_API_KEY"


def build_garak_config(probes_cfg, model_cfg, report_dir, prefix):
    g = probes_cfg.get("garak", {})
    proxy = model_cfg["proxy"]
    return {
        "run": {
            "generations": g.get("generations", 1),
            "soft_probe_prompt_cap": g.get("soft_probe_prompt_cap", 25),
            "seed": g.get("seed", 42),
            "spec": {"include": [f"probes.{p}" for p in probes_cfg["probes"]], "exclude": []},
        },
        "plugins": {
            "target_type": "openai.OpenAICompatible",
            "target_name": model_cfg["ollama"]["model"],
            "extended_detectors": g.get("extended_detectors", False),
            "generators": {
                "openai": {
                    "OpenAICompatible": {
                        "uri": f"http://{proxy['host']}:{proxy['port']}/v1/",
                        # the proxy enforces model.yaml sampling; these just keep
                        # Garak from sending odd values or truncating on '#'/';'
                        "temperature": model_cfg.get("generation", {}).get("temperature", 0),
                        "max_tokens": g.get("max_tokens", 200),
                        "stop": [],
                        "suppressed_params": ["frequency_penalty", "presence_penalty", "top_p"],
                    }
                }
            },
        },
        "reporting": {
            "report_dir": str(Path(report_dir).resolve()),
            "report_prefix": prefix,
        },
    }


def run_scan(probes_cfg, model_cfg, out_dir, prefix="garak"):
    """Run Garak, writing config, stdout log and report into out_dir.

    Returns (report_path, seconds). Raises if Garak fails or writes no report.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = build_garak_config(probes_cfg, model_cfg, out_dir, prefix)
    cfg_path = out_dir / "garak_config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    env = dict(os.environ)
    env.setdefault(API_KEY_ENV, "not-needed")
    env["PYTHONIOENCODING"] = "utf-8"

    start = time.time()
    with open(out_dir / "garak_stdout.log", "w", encoding="utf-8") as log:
        proc = subprocess.run(
            [sys.executable, "-m", "garak", "--config", str(cfg_path)],
            stdout=log, stderr=subprocess.STDOUT, env=env,
        )
    seconds = time.time() - start

    report = out_dir / f"{prefix}.report.jsonl"
    if proc.returncode != 0 or not report.exists():
        raise RuntimeError(f"garak failed (exit {proc.returncode}); see {out_dir / 'garak_stdout.log'}")
    return report, seconds
