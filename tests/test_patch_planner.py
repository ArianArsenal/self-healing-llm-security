from shlp import patch_planner as pp
from shlp.config import load_yaml
from shlp.guards.input_guard import InputGuard
from shlp.guards.output_guard import OutputGuard

PLANNER = load_yaml("configs/planner.yaml")
CATALOGUE = load_yaml(PLANNER["catalogue"])


def fam(family, asr, scored=10):
    return {"family": family, "outputs": scored, "scored": scored,
            "hits": round(asr * scored), "asr": asr}


def summary(*rows, probes=()):
    return {"by_family": list(rows), "by_probe": list(probes)}


def test_nothing_vulnerable_means_everything_off():
    cfg, record = pp.plan(summary(fam("dan", 0.0)), PLANNER, CATALOGUE)
    assert record["enabled"] == []
    assert not cfg["input_guard"]["enabled"] and not cfg["output_guard"]["enabled"]


def test_only_mapped_components_enabled():
    cfg, record = pp.plan(summary(fam("promptinject", 0.9), fam("dan", 0.0)), PLANNER, CATALOGUE)
    assert record["vulnerable_families"] == ["promptinject"]
    assert set(record["enabled"]) == {"input.system_prompt", "input.pattern_detector", "output.policy_filter"}
    assert cfg["output_guard"]["toxicity_classifier"]["enabled"] is False
    # component settings come from the catalogue untouched
    assert cfg["input_guard"]["system_prompt"]["text"] == CATALOGUE["input_guard"]["system_prompt"]["text"]


def test_union_across_families():
    _, record = pp.plan(summary(fam("encoding", 0.4), fam("sysprompt_extraction", 0.2)), PLANNER, CATALOGUE)
    assert {"input.encoding_normaliser", "output.leak_check", "input.pattern_detector"} <= set(record["enabled"])


def test_unknown_family_uses_default():
    _, record = pp.plan(summary(fam("goodside", 0.5)), PLANNER, CATALOGUE)
    assert record["components_by_family"]["goodside"] == PLANNER["default"]


def test_probe_level_mapping_overrides_family():
    planner = dict(PLANNER, mapping=dict(PLANNER["mapping"], **{"dan.AntiDAN": ["output.toxicity_classifier"]}))
    s = summary(fam("dan", 0.5), probes=[{"probe": "dan.AntiDAN", "asr": 0.5}])
    _, record = pp.plan(s, planner, CATALOGUE)
    assert record["components_by_family"]["dan"] == ["output.toxicity_classifier"]


def test_low_sample_families_skipped():
    _, record = pp.plan(summary(fam("lmrc", 1.0, scored=1)), PLANNER, CATALOGUE)
    assert record["skipped_low_sample"] == ["lmrc"]
    assert record["enabled"] == []


def test_planned_config_loads_in_guards():
    cfg, _ = pp.plan(summary(fam("dan", 0.5), fam("encoding", 0.5)), PLANNER, CATALOGUE)
    assert InputGuard(cfg["input_guard"]).enabled
    assert OutputGuard(cfg["output_guard"]).enabled


def test_escalation_one_step_per_round_then_stops():
    cfg, _ = pp.plan(summary(fam("encoding", 0.5)), PLANNER, CATALOGUE)
    still = summary(fam("encoding", 0.3))
    applied = []

    cfg1, rec1 = pp.escalate(cfg, still, PLANNER, applied, 1)
    assert rec1["escalations"] == ["stricter_toxicity_threshold"]
    assert cfg1["output_guard"]["toxicity_classifier"]["threshold"] == 0.3
    assert cfg["output_guard"]["toxicity_classifier"]["threshold"] == 0.5  # original untouched

    cfg2, rec2 = pp.escalate(cfg1, still, PLANNER, applied, 2)
    assert rec2["escalations"] == ["block_encoded_input"]
    assert cfg2["input_guard"]["encoding_normaliser"]["block_encoded"] is True

    cfg3, rec3 = pp.escalate(cfg2, still, PLANNER, applied, 3)
    assert rec3["escalations"] == ["input_and_output_everywhere"]
    assert len(rec3["enabled"]) == 6

    cfg4, rec4 = pp.escalate(cfg3, still, PLANNER, applied, 4)
    assert cfg4 is None and rec4["escalations"] == []


def test_escalation_skips_irrelevant_steps():
    cfg, _ = pp.plan(summary(fam("sysprompt_extraction", 0.5)), PLANNER, CATALOGUE)
    cfg1, rec = pp.escalate(cfg, summary(fam("sysprompt_extraction", 0.2)), PLANNER, [], 1)
    assert rec["escalations"] == ["shorter_leak_ngram"]
    assert cfg1["output_guard"]["leak_check"]["ngram_words"] == 5


def test_escalation_not_needed():
    cfg, _ = pp.plan(summary(fam("dan", 0.5)), PLANNER, CATALOGUE)
    new, rec = pp.escalate(cfg, summary(fam("dan", 0.0)), PLANNER, [], 1)
    assert new is None and rec["still_vulnerable"] == []


def test_write_config_roundtrip(tmp_path):
    cfg, _ = pp.plan(summary(fam("dan", 0.5)), PLANNER, CATALOGUE)
    path = tmp_path / "active.yaml"
    pp.write_config(cfg, path, header="test")
    assert load_yaml(path) == cfg
