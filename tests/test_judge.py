"""Tests the three-call pipeline's own logic with the model calls faked: the criteria cache, putting the judgment
back together, and scoring split criteria against an answer key. No API calls."""
import pytest
import prior_auth_checker
from evaluate import key_criterion, score_against_answer_key, first_review

EXTRACTED = {
    "criteria": [
        {"id": "I.A", "umbrella": "I.A", "text": "An in-person evaluation before the sleep test."},
        {"id": "III.B (pregnancy)", "umbrella": "III.B", "text": "Not pregnant."},
        {"id": "III.B (BMI)", "umbrella": "III.B", "text": "BMI under 35."},
    ],
    "administrative": [{"id": "Provider Qualifications", "text": "Performed by a certified surgeon."}],
}
#one requirement checked and satisfied, the least that supports a "met"
SATISFIED = [{"alternative": "all", "requirement": "it", "record": "shows it", "satisfied": "yes"}]

@pytest.fixture
def fake_model(tmp_path, monkeypatch):
    """Fakes everything judge_criteria calls outside this module's logic, and records each model call's purpose.
    The extraction answer is EXTRACTED; the judge says "met" for every criterion it's asked about, with one
    satisfied requirement."""
    calls = []
    def ask_claude(system, prompt, schema, effort, purpose, log_call=None, max_tokens=16000):
        calls.append(purpose)
        if purpose == "policy selection":
            return {"selected_lcd": "L1", "reason": "it fits"}
        if purpose == "extract criteria":
            return EXTRACTED
        ids = schema["properties"]["criteria"]["items"]["properties"]["criterion"]["enum"]
        return {"criteria": [{"criterion": i, "elements": SATISFIED, "verdict": "met", "evidence": ["R1"],
                              "explanation": "ok"} for i in ids],
                "decision": "covered", "decision_explanation": "all met"}
    monkeypatch.setattr(prior_auth_checker, "ask_claude", ask_claude)
    monkeypatch.setattr(prior_auth_checker, "extracted_criteria_path", tmp_path)
    monkeypatch.setattr(prior_auth_checker, "load_policy_text", lambda lcd_id: "the policy")
    monkeypatch.setattr(prior_auth_checker, "order_description", lambda code: "a device")
    monkeypatch.setattr(prior_auth_checker, "find_candidate_policies",
                        lambda query: [{"lcd_id": 1, "title": "A policy", "contractors": "", "chunks": ["text"]}])
    return calls

def test_criteria_are_extracted_once_then_reused(fake_model):
    first = prior_auth_checker.policy_criteria(1, "E0601", "E0601 a device")
    second = prior_auth_checker.policy_criteria(1, "E0601", "E0601 a device")
    assert fake_model == ["extract criteria"]
    assert first == second and first["criteria"] == EXTRACTED["criteria"]

def test_criteria_are_extracted_again_when_the_prompt_changes(fake_model, monkeypatch):
    prior_auth_checker.policy_criteria(1, "E0601", "E0601 a device")
    monkeypatch.setattr(prior_auth_checker, "EXTRACT_SYSTEM", "a changed prompt")
    prior_auth_checker.policy_criteria(1, "E0601", "E0601 a device")
    assert fake_model == ["extract criteria", "extract criteria"]

def test_repeated_ids_are_refused(fake_model, monkeypatch):
    """Tests that a list with two criteria of the same id isn't saved, since the judge's schema needs unique ids"""
    repeated = {"criteria": [EXTRACTED["criteria"][0]] * 2, "administrative": []}
    monkeypatch.setattr(prior_auth_checker, "ask_claude", lambda *args, **kwargs: repeated)
    with pytest.raises(RuntimeError, match="repeat an id"):
        prior_auth_checker.policy_criteria(1, "E0601", "E0601 a device")

def test_judge_can_only_name_listed_criteria():
    item = prior_auth_checker.judge_schema(["I.A", "Sleep Tests.1"])["properties"]["criteria"]["items"]
    assert item["properties"]["criterion"]["enum"] == ["I.A", "Sleep Tests.1"]
    assert item["additionalProperties"] is False

def test_judgment_is_a_list_in_the_policy_order(fake_model):
    """Tests that each listed criterion comes back once, in order, with its umbrella, policy text and evidence ids,
    and that the administrative requirements are passed along unjudged"""
    result = prior_auth_checker.judge_criteria("summary", "E0601", refs={"R1": "resource-1"})
    assert fake_model == ["policy selection", "extract criteria", "judge criteria"]  #the second check is off
    assert [c["criterion"] for c in result["criteria"]] == ["I.A", "III.B (pregnancy)", "III.B (BMI)"]
    assert result["criteria"][1] | {} == {"criterion": "III.B (pregnancy)", "umbrella": "III.B",
                                          "policy_text": "Not pregnant.", "elements": SATISFIED, "verdict": "met",
                                          "evidence": ["R1"], "explanation": "ok",
                                          "evidence_ids": ["resource-1"]}
    assert result["administrative"] == EXTRACTED["administrative"]
    assert result["decision"] == result["first_decision"] == "covered" and result["unjudged"] == []

def test_a_skipped_criterion_blocks_covered(fake_model, monkeypatch):
    """Tests that a criterion the judge skipped is listed as unjudged and left out, a repeated one keeps its first
    verdict, and the decision can't be 'covered' when something went unjudged"""
    def ask_claude(system, prompt, schema, effort, purpose, log_call=None, max_tokens=16000):
        if purpose != "judge criteria":
            return {"selected_lcd": "L1", "reason": ""} if purpose == "policy selection" else EXTRACTED
        verdict = {"elements": SATISFIED, "evidence": [], "explanation": ""}
        return {"criteria": [{"criterion": "I.A", "verdict": "met"} | verdict,
                             {"criterion": "III.B (BMI)", "verdict": "met"} | verdict,
                             {"criterion": "III.B (BMI)", "verdict": "not met"} | verdict],
                "decision": "covered", "decision_explanation": "all met."}
    monkeypatch.setattr(prior_auth_checker, "ask_claude", ask_claude)
    result = prior_auth_checker.judge_criteria("summary", "E0601")
    assert [(c["criterion"], c["verdict"]) for c in result["criteria"]] == [("I.A", "met"), ("III.B (BMI)", "met")]
    assert result["unjudged"] == ["III.B (pregnancy)"]
    assert result["decision"] == "insufficient information"

def test_an_unsupported_met_becomes_insufficient(fake_model, monkeypatch):
    """Tests that a "met" whose requirements aren't all satisfied in any alternative is changed to insufficient
    information, that one alternative fully satisfied is enough, and that the decision then can't be covered"""
    def element(alternative, satisfied):
        return {"alternative": alternative, "requirement": "r", "record": "", "satisfied": satisfied}
    elements = {
        "I.A": [element("1", "yes"), element("1", "no"), element("2", "yes"), element("2", "yes")],  #2 satisfies it
        "III.B (pregnancy)": [element("all", "yes"), element("all", "unknown")],  #not supported
        "III.B (BMI)": [element("1", "no"), element("2", "yes"), element("2", "no")],  #neither alternative
    }
    def ask_claude(system, prompt, schema, effort, purpose, log_call=None, max_tokens=16000):
        if purpose != "judge criteria":
            return {"selected_lcd": "L1", "reason": ""} if purpose == "policy selection" else EXTRACTED
        return {"criteria": [{"criterion": i, "elements": e, "verdict": "met", "evidence": [], "explanation": "ok."}
                             for i, e in elements.items()],
                "decision": "covered", "decision_explanation": "all met."}
    monkeypatch.setattr(prior_auth_checker, "ask_claude", ask_claude)
    result = prior_auth_checker.judge_criteria("summary", "E0601")
    assert [c["verdict"] for c in result["criteria"]] == ["met", "insufficient information", "insufficient information"]
    assert "Changed from met" in result["criteria"][1]["explanation"]
    assert result["decision"] == "insufficient information"

def test_no_elements_cant_support_met():
    assert not prior_auth_checker.some_alternative_satisfied([])

def test_second_check_only_makes_verdicts_stricter(fake_model, monkeypatch):
    """Tests that the second check runs on a covered decision, that its stricter verdicts replace "met" (keeping the
    first verdict), that a criterion it skips isn't confirmed, and that the decision follows: denied for a not met"""
    monkeypatch.setattr(prior_auth_checker, "SECOND_CHECK", True)
    fake_ask = prior_auth_checker.ask_claude
    def ask_claude(system, prompt, schema, effort, purpose, log_call=None, max_tokens=16000):
        if purpose != "verify criteria":
            return fake_ask(system, prompt, schema, effort, purpose, log_call)
        fake_model.append(purpose)
        assert "[yes] (alternative all) it: shows it" in prompt  #it sees the requirements the first review checked
        return {"criteria": [{"criterion": "I.A", "verdict": "met", "explanation": "fine"},
                             {"criterion": "III.B (BMI)", "verdict": "not met", "explanation": "BMI 36"}]}
    monkeypatch.setattr(prior_auth_checker, "ask_claude", ask_claude)
    result = prior_auth_checker.judge_criteria("summary", "E0601")
    assert [(c["verdict"], c.get("first_verdict")) for c in result["criteria"]] == [
        ("met", None), ("insufficient information", "met"), ("not met", "met")]
    assert "BMI 36" in result["criteria"][2]["explanation"]
    assert result["first_decision"] == "covered" and result["decision"] == "denied"
    #scored as before the second check, it's the first review's answer again
    before = first_review(result)
    assert before["decision"] == "covered" and {c["verdict"] for c in before["criteria"]} == {"met"}

def test_second_check_off_gives_the_first_review(fake_model):
    """Tests that with the second check off, the pipeline's answer is exactly the first review, which is how the
    elements version was measured from the elements-verifier-2 runs (evaluate.first_review)"""
    assert prior_auth_checker.SECOND_CHECK is False
    result = prior_auth_checker.judge_criteria("summary", "E0601")
    assert "verify criteria" not in fake_model
    assert first_review(result) == result

def test_second_check_skipped_unless_covered(fake_model, monkeypatch):
    monkeypatch.setattr(prior_auth_checker, "SECOND_CHECK", True)
    def ask_claude(system, prompt, schema, effort, purpose, log_call=None, max_tokens=16000):
        fake_model.append(purpose)
        if purpose != "judge criteria":
            return {"selected_lcd": "L1", "reason": ""} if purpose == "policy selection" else EXTRACTED
        return {"criteria": [{"criterion": c["id"], "elements": SATISFIED, "verdict": "not met", "evidence": [],
                              "explanation": ""} for c in EXTRACTED["criteria"]],
                "decision": "denied", "decision_explanation": ""}
    monkeypatch.setattr(prior_auth_checker, "ask_claude", ask_claude)
    result = prior_auth_checker.judge_criteria("summary", "E0601")
    assert "verify criteria" not in fake_model and result["decision"] == result["first_decision"] == "denied"

def test_no_criteria_means_insufficient_information(fake_model, monkeypatch):
    """Tests that a policy with nothing to judge for the order isn't called covered, and the judge isn't called"""
    monkeypatch.setattr(prior_auth_checker, "EXTRACT_SYSTEM", "another prompt")  #not the cached list
    empty = {"criteria": [], "administrative": []}
    fake_ask = prior_auth_checker.ask_claude
    def ask_claude(system, prompt, schema, effort, purpose, log_call=None, max_tokens=16000):
        return empty if purpose == "extract criteria" else fake_ask(system, prompt, schema, effort, purpose, log_call)
    monkeypatch.setattr(prior_auth_checker, "ask_claude", ask_claude)
    result = prior_auth_checker.judge_criteria("summary", "E0601")
    assert result["decision"] == "insufficient information" and result["criteria"] == []
    assert "judge criteria" not in fake_model

def test_scored_by_own_label_before_umbrella():
    ids = {"Sleep Tests.1": {}, "Limitations.3": {}}
    assert key_criterion({"criterion": "Sleep Tests.1", "umbrella": "Sleep Tests"}, ids) == "Sleep Tests.1"
    assert key_criterion({"criterion": "Limitations.3 (pregnancy)", "umbrella": "Limitations.3"}, ids) == "Limitations.3"
    assert key_criterion({"criterion": "Contraindication: pregnancy", "umbrella": "Limitations.3"}, ids) == "Limitations.3"
    #older results have no umbrella
    assert key_criterion({"criterion": "Limitations.3 (pregnancy)"}, ids) == "Limitations.3"

def test_split_criteria_merge_into_one_verdict():
    """Tests that a split criterion is scored as one answer-key criterion, which any one 'not met' item fails"""
    key = {"case_id": "case_x", "accepted_policies": ["L1"], "expected_decision": "denied",
           "criteria": {"III.B": {"verdict": "not met", "evidence": []}}}
    result = {"selected_policy": "L1", "decision": "denied", "criteria": [
        {"criterion": "III.B (pregnancy)", "umbrella": "III.B", "verdict": "met"},
        {"criterion": "III.B (BMI)", "umbrella": "III.B", "verdict": "not met"}]}
    score = score_against_answer_key(result, key)
    assert score["criteria"] == [{"criterion": "III.B", "expected": "not met", "got": "not met", "correct": True,
                                  "evidence_expected": 0, "evidence_cited": 0}]
    assert score["extra_criteria"] == []
