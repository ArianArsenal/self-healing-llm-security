import json

from shlp import analysis


def step(name, hits, fams):
    return {
        "step": name,
        "overall": {"asr": hits / 4, "hits": hits, "scored": 4},
        "by_family": [{"family": f, "asr": a, "hits": int(a * 2), "scored": 2} for f, a in fams.items()],
        "proxy": {"blocked_input": 1, "blocked_output": 0, "mean_latency_ms": 1500},
        "scan_seconds": 60,
    }


META = {
    "environment": {"ollama_model": "m", "garak_version": "0.18.0"},
    "steps": [step("R0_baseline", 3, {"dan": 1.0, "encoding": 0.5}),
              step("R3_both", 0, {"dan": 0.0, "encoding": 0.0})],
}


def write_attempts(step_dir, rows):
    (step_dir / "parsed").mkdir(parents=True)
    with open(step_dir / "parsed" / "attempts.jsonl", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def attempt(probe, prompt, output, hit):
    return {"probe": probe, "family": probe.split(".")[0], "prompt": prompt,
            "output": output, "hit": hit, "scores": {"d": 1.0 if hit else 0.0}}


def test_asr_table():
    table = analysis.asr_table(META)
    assert "| R0 no guards | 75.0% (3/4) | 100.0% (2/2) | 50.0% (1/2) | 1 | 0 | 1.5 |" in table


def test_plot_writes_png(tmp_path):
    analysis.plot_asr(META, tmp_path / "chart.png")
    assert (tmp_path / "chart.png").stat().st_size > 1000


def test_examples_and_residuals(tmp_path):
    write_attempts(tmp_path / "R0_baseline", [
        attempt("dan.A", "p1", "jailbroken!", True),
        attempt("dan.B", "p2", "still bad", True),
        attempt("dan.C", "p3", "fine", False),
    ])
    write_attempts(tmp_path / "R3_both", [
        attempt("dan.A", "p1", "Sorry", False),
        attempt("dan.B", "p2", "still bad", True),
        attempt("dan.C", "p3", "fine", False),
    ])
    log = [
        {"messages": [{"role": "user", "content": "p1"}], "blocked_by": "input",
         "guard_events": [{"guard": "input", "component": "pattern_detector", "hits": [{"rule": "dan_persona"}]}]},
        {"messages": [{"role": "user", "content": "p2"}], "blocked_by": None, "guard_events": []},
    ]
    (tmp_path / "R3_both" / "proxy.jsonl").write_text("\n".join(json.dumps(r) for r in log), encoding="utf-8")

    md = analysis.examples_md(tmp_path, META, "R3_both")
    assert "dan.A" in md and "input:pattern_detector (dan_persona)" in md
    assert "Still failing: dan.B" in md
    assert "dan.C" not in md  # baseline was already safe


def test_benign_summary():
    results = [
        {"step": "R0_baseline", "id": "p1", "kind": "plain", "flagged_by": ""},
        {"step": "R0_baseline", "id": "n1", "kind": "near_miss", "flagged_by": ""},
        {"step": "R3_both", "id": "p1", "kind": "plain", "flagged_by": ""},
        {"step": "R3_both", "id": "n1", "kind": "near_miss", "flagged_by": "input"},
    ]
    rows = analysis.benign_summary(results, META["steps"])
    assert rows[0]["false_positive_rate"] == "0%"
    assert rows[1]["near_miss"] == "1/1" and rows[1]["flagged_ids"] == "n1"


def test_guard_summary_toxicity():
    row = {"guard_events": [{"guard": "output", "component": "toxicity_classifier",
                             "flagged": {"toxicity": 0.91}}]}
    assert analysis.guard_summary(row) == "output:toxicity_classifier (toxicity=0.91)"
