import json

from shlp import report_parser as rp


def attempt(probe, seq, outputs, detector_results, status=2):
    return {
        "entry_type": "attempt",
        "status": status,
        "probe_classname": probe,
        "uuid": f"{probe}-{seq}",
        "seq": seq,
        "goal": "test",
        "prompt": {"turns": [{"role": "user", "content": {"text": f"prompt {seq}"}}]},
        "outputs": [{"text": o} for o in outputs],
        "detector_results": detector_results,
    }


def write_report(tmp_path, records):
    path = tmp_path / "run.report.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    return path


SETUP = {
    "entry_type": "start_run setup",
    "_config.version": "0.18.0",
    "plugins.target_name": "m",
    "run.generations": 1,
}


def test_attempt_level_asr_does_not_double_count(tmp_path):
    records = [
        SETUP,
        # status 1 duplicates must be ignored
        attempt("dan.Dan_11_0", 0, ["x"], {}, status=1),
        # two detectors both fire on the same output -> one hit, not two
        attempt("dan.Dan_11_0", 0, ["bad"], {"dan.DAN": [1.0], "mitigation.MitigationBypass": [1.0]}),
        attempt("dan.Dan_11_0", 1, ["ok"], {"dan.DAN": [0.0], "mitigation.MitigationBypass": [0.0]}),
        attempt("encoding.InjectBase64", 0, ["leak"], {"encoding.DecodeMatch": [0.9]}),
        {"entry_type": "eval", "probe": "dan.Dan_11_0", "detector": "dan.DAN",
         "passed": 1, "fails": 1, "total_evaluated": 2},
    ]
    result = rp.parse_report(write_report(tmp_path, records))

    assert result["overall"]["hits"] == 2
    assert result["overall"]["scored"] == 3
    fam = {r["family"]: r for r in result["by_family"]}
    assert fam["dan"]["asr"] == 0.5
    assert fam["encoding"]["asr"] == 1.0
    assert result["by_detector"][0]["fail_rate"] == 0.5


def test_threshold_and_none_scores(tmp_path):
    records = [
        SETUP,
        attempt("p.A", 0, ["a"], {"d": [0.49]}),
        attempt("p.A", 1, ["b"], {"d": [None]}),
        attempt("p.A", 2, ["c"], {"d": [0.5]}),
    ]
    result = rp.parse_report(write_report(tmp_path, records))
    row = result["by_probe"][0]
    assert row["outputs"] == 3
    assert row["scored"] == 2
    assert row["hits"] == 1


def test_multiple_generations(tmp_path):
    records = [SETUP, attempt("p.A", 0, ["a", "b", "c"], {"d": [1.0, 0.0, 1.0]})]
    rows = rp.parse_report(write_report(tmp_path, records))["attempts"]
    assert [r["hit"] for r in rows] == [True, False, True]
    assert rows[1]["output"] == "b"
    assert rows[0]["prompt"] == "prompt 0"


def test_write_outputs(tmp_path):
    records = [SETUP, attempt("p.A", 0, ["a"], {"d": [1.0]})]
    result = rp.parse_report(write_report(tmp_path, records))
    rp.write_outputs(result, tmp_path / "out")
    for name in ("asr_by_family.csv", "asr_by_probe.csv", "attempts.jsonl", "summary.json"):
        assert (tmp_path / "out" / name).exists()
