import sqlite3
from datetime import date
import pytest
from types import SimpleNamespace
import prior_auth_checker
import analyze_monitoring
import monitoring
from monitoring import validate_bundle, patient_profile, log_request, record_feedback

TODAY = date(2026, 6, 1)

def make_bundle(birth="1955-03-02", gender="male", extra=()):
    """Helper function that returns a minimal valid bundle: one patient and one condition about them"""
    patient = {"resourceType": "Patient", "id": "p1", "gender": gender, "birthDate": birth, "address": [{"state": "MA"}]}
    condition = {"resourceType": "Condition", "id": "c1", "subject": {"reference": "urn:uuid:p1"},
                 "onsetDateTime": "2025-01-15T10:00:00Z"}
    return {"resourceType": "Bundle", "entry": [{"resource": r} for r in (patient, condition, *extra)]}

@pytest.fixture(autouse=True)
def temporary_db(tmp_path, monkeypatch):
    """Points the monitoring database at a temporary file, so tests never touch data/monitoring.db"""
    monkeypatch.setattr(monitoring, "db_path", tmp_path / "monitoring.db")

def test_valid_bundle_passes():
    """Tests that a minimal, valid bundle has no errors or warnings"""
    assert validate_bundle(make_bundle(), TODAY) == ([], [])

def test_not_a_bundle_fails():
    """Tests that JSON that isn't a FHIR Bundle is an error"""
    errors, _ = validate_bundle({"resourceType": "Patient"}, TODAY)
    assert errors

def test_missing_patient_fails():
    """Tests that a bundle without a Patient resource is an error"""
    bundle = make_bundle()
    bundle["entry"] = bundle["entry"][1:]
    errors, _ = validate_bundle(bundle, TODAY)
    assert errors

def test_future_birth_date_fails():
    """Tests that a birth date after today is an error"""
    errors, _ = validate_bundle(make_bundle(birth="2030-01-01"), TODAY)
    assert errors

def test_future_resource_warns():
    """Tests that a resource dated after today is a warning, but the record can still be judged"""
    later = {"resourceType": "Observation", "id": "o1", "subject": {"reference": "urn:uuid:p1"},
             "effectiveDateTime": "2027-01-01"}
    errors, warnings = validate_bundle(make_bundle(extra=[later]), TODAY)
    assert not errors
    assert any("in the future" in w for w in warnings)

def test_other_patient_reference_warns():
    """Tests that a resource about a different patient is a warning"""
    stranger = {"resourceType": "Observation", "id": "o1", "subject": {"reference": "Patient/p2"},
                "effectiveDateTime": "2025-02-01"}
    _, warnings = validate_bundle(make_bundle(extra=[stranger]), TODAY)
    assert any("different patient" in w for w in warnings)

def test_profile_is_de_identified():
    """Tests that the profile holds an age band and state, not the birth date or id"""
    profile = patient_profile(make_bundle())
    assert profile == {"gender": "male", "age_band": "65-69", "state": "MA", "resource_count": 2}

def test_age_band_groups_90_and_older():
    """Tests that ages 90 and over share one band, as HIPAA Safe Harbor requires"""
    assert monitoring.age_band(89) == "85-89"
    assert monitoring.age_band(97) == "90+"

def test_feedback_is_saved_once():
    """Tests that feedback is saved on a logged request, and a second submission doesn't overwrite it"""
    row_id = log_request({"status": "ok", "order_code": "E0601", "validation_warnings": []})
    assert record_feedback(row_id, "unsure")
    assert not record_feedback(row_id, "correct")
    with sqlite3.connect(monitoring.db_path) as conn:
        assert conn.execute("SELECT feedback FROM requests WHERE id = ?", (row_id,)).fetchone() == ("unsure",)

def test_unknown_feedback_is_rejected():
    """Tests that a feedback value other than the buttons' isn't saved"""
    row_id = log_request({"status": "ok", "order_code": "E0601"})
    assert not record_feedback(row_id, "<script>")

def test_new_columns_are_added_to_an_old_table():
    """Tests that a database made before a column was added gets the column, and keeps its rows"""
    with sqlite3.connect(monitoring.db_path) as conn:
        conn.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, status TEXT NOT NULL)")
        conn.execute("INSERT INTO requests (created_at, status) VALUES ('2026-01-01', 'ok')")
    assert log_request({"status": "ok", "criteria": [{"criterion": "I.A", "verdict": "met"}]}) == 2

def test_wrong_criteria_lists_disagreements():
    """Tests that analysis finds the test-case criteria whose verdict didn't match the answer key"""
    log_request({"status": "ok", "test_case": "case_001", "order_code": "E0601", "scored_criteria": [
        {"criterion": "I.A", "expected": "met", "got": "met"},
        {"criterion": "I.B", "expected": "not met", "got": "met"}]})
    wrong = analyze_monitoring.wrong_criteria()
    assert wrong[["criterion", "expected", "got"]].values.tolist() == [["I.B", "not met", "met"]]

def test_no_feedback_on_failed_requests():
    """Tests that feedback can't be given on a request that has no decision"""
    row_id = log_request({"status": "invalid order", "order_code": "XYZ"})
    assert not record_feedback(row_id, "correct")

def fake_response(stop_reason="end_turn", input_tokens=12_000, output_tokens=800):
    """Helper function that returns an object shaped like the SDK's response, with the fields the logger reads"""
    usage = SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                            cache_creation_input_tokens=None, cache_read_input_tokens=None)
    return SimpleNamespace(model="claude-haiku-5-5", stop_reason=stop_reason, stop_details=None, usage=usage,
                           content=[SimpleNamespace(type="text", text='{"answer": "yes"}')])

def logged_calls():
    with sqlite3.connect(monitoring.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("SELECT * FROM llm_calls ORDER BY id")]

def test_call_logger_saves_tokens_and_time():
    log_call = monitoring.call_logger("evaluation", "check-1", run_id=2, case_id="case_001")
    log_call("judge criteria", fake_response(), 12.3456)
    [call] = logged_calls()
    assert call | {"id": None, "created_at": None} == {
        "id": None, "created_at": None, "source": "evaluation", "run_id": 2, "request_id": "check-1",
        "case_id": "case_001", "pipeline_version": prior_auth_checker.PIPELINE_VERSION, "purpose": "judge criteria", "model_name": "claude-haiku-5-5", "stop_reason": "end_turn",
        "input_tokens": 12_000, "output_tokens": 800, "cache_creation_input_tokens": None,
        "cache_read_input_tokens": None, "latency_seconds": 12.35}

def streaming_client(response):
    """A stand-in for the Anthropic client whose streamed calls (client.messages.stream) all end in response"""
    class Stream:
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def get_final_message(self):
            return response
    return SimpleNamespace(messages=SimpleNamespace(stream=lambda **_: Stream()))

def test_refused_calls_are_logged(monkeypatch):
    """Tests that a refused call is logged before ask_claude raises, since it's billed too"""
    fake_client = streaming_client(fake_response("refusal"))
    monkeypatch.setattr(prior_auth_checker, "client", fake_client)
    log_call = monitoring.call_logger("website", "check-1")
    with pytest.raises(RuntimeError):
        prior_auth_checker.ask_claude("system", "prompt", {}, "low", "policy selection", log_call)
    assert [call["stop_reason"] for call in logged_calls()] == ["refusal"]

def test_calls_of_one_check_share_its_request_id(monkeypatch):
    """Tests that a check's calls are logged under the id that's also on its requests row, so the tables join"""
    fake_client = streaming_client(fake_response())
    monkeypatch.setattr(prior_auth_checker, "client", fake_client)
    request_id = monitoring.new_request_id()
    log_call = monitoring.call_logger("website", request_id)
    for purpose in ("policy selection", "judge criteria"):
        prior_auth_checker.ask_claude("system", "prompt", {}, "low", purpose, log_call)
    log_request({"status": "ok", "request_id": request_id})
    with sqlite3.connect(monitoring.db_path) as conn:
        joined = conn.execute("SELECT purpose FROM requests JOIN llm_calls USING (request_id) ORDER BY llm_calls.id")
        assert [row[0] for row in joined] == ["policy selection", "judge criteria"]

def test_call_cost():
    """Tests the cost of a call, at the standard and long-prompt prices"""
    assert analyze_monitoring.call_cost("claude-haiku-5-5", 50_000, 1_000_000) == pytest.approx(0.005 + 0.50)
    assert analyze_monitoring.call_cost("claude-haiku-5-5", 200_000, 1_000) == pytest.approx(0.1 + 0.0025)
    assert analyze_monitoring.call_cost("claude-opus-5-5", 10_000, 1_000) == pytest.approx(0.04 + 0.02)

def test_call_cost_refuses_what_it_cant_price():
    with pytest.raises(KeyError):
        analyze_monitoring.call_cost("claude-unknown", 100, 100)
    with pytest.raises(ValueError):
        analyze_monitoring.call_cost("claude-haiku-5-5", 100, 100, cache_read_input_tokens=50)

def test_checks_total_their_calls():
    """Tests that analysis adds up each check's calls, and keeps separate checks apart"""
    for request_id in ("check-1", "check-2"):
        log_call = monitoring.call_logger("evaluation", request_id, run_id=1, case_id="case_001")
        log_call("policy selection", fake_response(input_tokens=5_000, output_tokens=100), 2.0)
        log_call("judge criteria", fake_response(input_tokens=15_000, output_tokens=900), 20.0)
    per_check = analyze_monitoring.checks("evaluation")
    assert per_check["calls"].tolist() == [2, 2]
    assert per_check["input_tokens"].tolist() == [20_000, 20_000]
    assert per_check["latency_seconds"].tolist() == [22.0, 22.0]
    assert per_check["cost"].tolist() == pytest.approx([0.0025, 0.0025])

def test_analysis_reads_empty_values():
    """Tests that analysis loads columns where some rows are empty and others aren't, which pandas reads as NaN"""
    log_request({"status": "invalid order", "order_code": "XYZ"})
    log_request({"status": "ok", "order_code": "E0601", "criteria": [{"criterion": "I.A", "verdict": "met"}]})
    assert sorted(analyze_monitoring.load_requests()["criteria"].map(len)) == [0, 1]

    log_call = monitoring.call_logger("evaluation", "check-1")
    log_call("policy selection", fake_response(), 1.0)
    cached = fake_response()
    cached.usage.cache_read_input_tokens = 0
    log_call("judge criteria", cached, 1.0)
    assert len(analyze_monitoring.llm_calls()) == 2
