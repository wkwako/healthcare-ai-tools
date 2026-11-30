import json
import collect_results
import evaluate
from confidence_intervals import bootstrap, case_tallies

def decision(case_id, expected, predicted):
    return {"case_id": case_id, "policy_correct": True, "expected_decision": expected, "predicted_decision": predicted,
            "decision_correct": expected == predicted}

def test_tallies_keep_a_case_together_across_runs():
    """Tests that a case's judgments from every run are counted under that case"""
    runs = {1: ([decision("a", "denied", "covered"), decision("b", "covered", "covered")], []),
            2: ([decision("a", "denied", "covered"), decision("b", "covered", "covered")], [])}
    tallies = case_tallies(runs)
    assert tallies["a"]["false covered"] == [2, 2] and tallies["a"]["decisions"] == [0, 2]
    assert tallies["b"]["false covered"] == [0, 2] and tallies["b"]["decisions"] == [2, 2]

def test_no_errors_gives_a_zero_width_interval():
    assert bootstrap([(6, 6)] * 10) == (1.0, 1.0, 1.0)

def test_interval_contains_the_rate_and_repeats():
    """Tests that the interval brackets the pooled rate, and the fixed seed gives the same interval every time"""
    counts = [(6, 6)] * 8 + [(0, 6)] * 2
    rate, low, high = bootstrap(counts)
    assert rate == 0.8 and low < rate < high
    assert bootstrap(counts) == (rate, low, high)

def test_one_hard_case_is_one_case_not_six():
    """Tests that resampling cases (not judgments) widens the interval when the errors all come from one case:
    1 case wrong in all 6 runs is less certain than 6 cases each wrong once"""
    one_case = [(0, 6)] + [(6, 6)] * 19
    spread = [(5, 6)] * 6 + [(6, 6)] * 14
    _, low_one, high_one = bootstrap(one_case)
    _, low_spread, high_spread = bootstrap(spread)
    assert high_one - low_one > high_spread - low_spread

def test_an_earlier_version_is_read_as_saved(tmp_path, monkeypatch):
    """Tests that a result in an earlier version's folder counts as current even though it no longer matches the
    pipeline, while the same result in the current version's folder is stale"""
    monkeypatch.setattr(evaluate, "results_path", tmp_path / "current")
    key = {"case_id": "case_001"}
    for folder in ("current", "old"):
        (tmp_path / folder / "run_1").mkdir(parents=True)
        (tmp_path / folder / "run_1" / "case_001_result.json").write_text(json.dumps({"pipeline_sha256": "old"}))
    monkeypatch.setattr(collect_results, "is_current", lambda result, key: False)
    assert collect_results.load_saved_result(key, 1)[1] == "stale"
    assert collect_results.load_saved_result(key, 1, version="old")[1] == "current"
