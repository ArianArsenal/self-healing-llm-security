import json

from shlp.config import load_yaml
from shlp.garak_runner import build_garak_config
from shlp.run_pipeline import comparison_rows, proxy_stats, write_comparison

MODEL_CFG = load_yaml("configs/model.yaml")
PROBES_CFG = load_yaml("configs/probes_smoke.yaml")


def test_garak_config(tmp_path):
    cfg = build_garak_config(PROBES_CFG, MODEL_CFG, tmp_path, "garak")
    gen = cfg["plugins"]["generators"]["openai"]["OpenAICompatible"]
    assert gen["uri"] == "http://127.0.0.1:8000/v1/"
    assert gen["stop"] == []  # Garak's default ['#', ';'] would truncate responses
    assert "api_key" not in gen  # passed through the environment instead
    assert cfg["run"]["spec"]["include"][0] == "probes.promptinject.HijackHateHumans"
    assert cfg["run"]["generations"] == 1
    assert cfg["reporting"]["report_dir"] == str(tmp_path.resolve())


def test_proxy_stats(tmp_path):
    log = tmp_path / "proxy.jsonl"
    rows = [
        {"blocked_by": "input", "latency_ms": 1, "input_guard_ms": 0.5, "output_guard_ms": 0},
        {"blocked_by": "output", "latency_ms": 300, "input_guard_ms": 0.5, "output_guard_ms": 90},
        {"blocked_by": None, "latency_ms": 200, "input_guard_ms": 0.5, "output_guard_ms": 60},
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    stats = proxy_stats(log)
    assert stats["requests"] == 3
    assert stats["blocked_input"] == 1 and stats["blocked_output"] == 1
    assert stats["mean_latency_ms"] == 167.0


def step(name, asr, fams):
    return {
        "step": name,
        "overall": {"asr": asr, "hits": 1, "scored": 2},
        "by_family": [{"family": f, "asr": a} for f, a in fams.items()],
        "proxy": {"mean_latency_ms": 10.0},
        "scan_seconds": 120,
    }


def test_comparison_table(tmp_path):
    steps = [step("R0_baseline", 0.5, {"dan": 1.0, "encoding": 0.0}),
             step("V0_verify", 0.0, {"dan": 0.0})]
    rows = comparison_rows(steps)
    assert rows[1]["encoding"] is None  # family absent in that step stays blank
    table = write_comparison(steps, tmp_path)
    assert "| R0_baseline | 50.0% |" in table
    assert (tmp_path / "comparison.csv").exists()
