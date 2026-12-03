"""Runs test cases through the prior authorization checker and scores them against their answer keys.

    python evaluate.py                     #every case; judges only cases without a saved result
    python evaluate.py case_001 case_004   #just these cases
    python evaluate.py --rejudge case_004  #ignore the saved result and call the model again
    python evaluate.py --runs 5            #judge each case 5 times, to measure run-to-run variance

Each case costs two model calls, selection and judging (~1-2 minutes); the criteria list for each policy and order
is extracted once and reused. Results are saved to
data/eval_results/<model>/<pipeline version>/, so rerunning rescores saved results instead of paying for new calls. A case is judged again
automatically if the patient summary the model reads changed since its result was saved (the patient file was rebuilt,
or summarize_fhir_record changed), or if the model, prompts or output schema did.

Repeat runs are independent samples of the same cases, saved in run_1/, run_2/, ... in that folder, each cached the
same way. analyze_results.py reports across them, and a full evaluation ends with
confidence intervals over every saved run (see confidence_intervals.py). The pipeline version is PIPELINE_VERSION in prior_auth_checker.py;
renaming it starts a new, empty folder, so the previous version's results stay to compare against.

Each model call's tokens and time are logged to the llm_calls table of the monitoring database (see monitoring.py),
with the run and case, so analyze_monitoring.py can report each run's latency and cost. Reused results aren't logged.

The scorer (score_against_answer_key) lives here rather than in prior_auth_checker.py, which is only the system
under test: the pipeline never scores itself.
"""
import argparse
import hashlib
import json
import re
from collections import Counter
from functools import cache
from pathlib import Path

import anthropic
import prior_auth_checker
from prior_auth_checker import summarize_fhir_record, judge_criteria

cases_path = Path(__file__).parent / "data" / "modified_patient_data"
#one folder per model, so results from different models are kept side by side for comparison
results_path = (Path(__file__).parent / "data" / "eval_results" / prior_auth_checker.MODEL
                / prior_auth_checker.PIPELINE_VERSION)

def load_answer_keys(case_ids=None):
    keys = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(cases_path.glob("*_answer_key.json"))]
    if case_ids:
        missing = set(case_ids) - {k["case_id"] for k in keys}
        if missing:
            raise SystemExit(f"No answer key for: {', '.join(sorted(missing))}")
        keys = [k for k in keys if k["case_id"] in case_ids]
    return keys

def file_fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

@cache
def summary_fingerprint(path):
    """A hash of the summary the model reads for a patient file. It changes when the file is rebuilt or when
    summarize_fhir_record changes what it writes, either of which can change a verdict. Cached, since each run checks
    every case."""
    summary, _ = summarize_fhir_record(path)
    return hashlib.sha256(summary.encode("utf-8")).hexdigest()

def pipeline_fingerprint():
    """Changes whenever the model, prompts or output schemas change, since any of those can change a verdict. The
    judge's schema is built per criteria list, so its shape is fingerprinted with a placeholder id."""
    p = prior_auth_checker
    parts = [p.MODEL, p.SYNTHETIC_DATA_NOTE, p.SELECT_SYSTEM, p.EXTRACT_SYSTEM, json.dumps(p.EXTRACT_SCHEMA, sort_keys=True),
             p.JUDGE_SYSTEM, json.dumps(p.judge_schema(["criterion id"]), sort_keys=True),
             p.VERIFY_SYSTEM, json.dumps(p.verify_schema(["criterion id"]), sort_keys=True),
             f"second check {p.SECOND_CHECK}"]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()

def is_current(result, key):
    """Whether a saved result was judged on the summary the model would read now, with this pipeline"""
    return (result.get("summary_sha256") == summary_fingerprint(cases_path / key["patient_file"])
            and result.get("pipeline_sha256") == pipeline_fingerprint())

def version_path(version=None):
    """A pipeline version's results folder: the current version's (results_path), or an earlier one's by name"""
    return results_path.parent / version if version else results_path

def run_path(run=1, version=None):
    """Where a run's results are saved: run_1/, run_2/, ... in the version's folder"""
    return version_path(version) / f"run_{run}"

def saved_runs(version=None):
    """The run numbers that have a results folder"""
    return sorted(int(p.name.removeprefix("run_")) for p in version_path(version).glob("run_*") if p.is_dir())

def get_result(key, rejudge=False, run=1):
    """The tool's result for a case in a given run: the saved one, or a new judge_criteria() run (which is then
    saved). A saved result is only reused if neither the patient summary nor the pipeline (model, prompts, schema)
    has changed since it was judged; otherwise it is judged again."""
    folder = run_path(run)
    saved = folder / f"{key['case_id']}_result.json"
    patient_file = cases_path / key["patient_file"]
    if saved.exists() and not rejudge:
        result = json.loads(saved.read_text(encoding="utf-8"))
        if is_current(result, key):
            return result
        print(f"{key['case_id']}: the patient summary or pipeline changed since the saved result, judging again")
    import monitoring   #here rather than at the top, since monitoring imports this module
    log_call = monitoring.call_logger("evaluation", monitoring.new_request_id(), run_id=run, case_id=key["case_id"])
    summary, refs = summarize_fhir_record(patient_file)
    result = judge_criteria(summary, key["order"]["code"], refs, log_call) | {
        "summary_sha256": summary_fingerprint(patient_file), "pipeline_sha256": pipeline_fingerprint()}
    folder.mkdir(parents=True, exist_ok=True)
    saved.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return result

def criterion_label(label):
    """Normalizes a criterion label so "Sleep Tests.4", "Sleep Tests 4" and "sleep tests.4" all match"""
    return re.sub(r"[^a-z0-9]+", " ", label.lower()).strip()

def matching_id(label, ids):
    """The checklist ID a model's label starts with, ignoring any description after it, so "Limitations.3 (BMI 35
    or more)" and "Limitations.3: no neuromuscular disease" both match "Limitations.3"; the label itself if none
    does. The ID must end at a word break, so "Sleep Tests.10" doesn't match "Sleep Tests.1"."""
    label = criterion_label(label)
    starts = [i for i in ids if label == criterion_label(i) or label.startswith(criterion_label(i) + " ")]
    return max(starts, key=len) if starts else label

def key_criterion(criterion, ids):
    """The checklist ID a judged criterion is scored as: its own label's, or else its umbrella's, the requirement a
    split criterion came from (e.g. "Limitations.3" for "Limitations.3 (pregnancy)"). Its own label comes first, since
    the model may give items the key lists separately (Sleep Tests.1, .3, .4) a shared umbrella ("Sleep Tests")."""
    label = matching_id(criterion["criterion"], ids)
    if label in ids or "umbrella" not in criterion:
        return label
    return matching_id(criterion["umbrella"], ids)

#when the model splits one criterion into several items (e.g. one per listed contraindication), the combined verdict
#is the first of these any item has: one "not met" fails the criterion, and it's only "met" if every item is
MERGE_ORDER = ["not met", "insufficient information", "met", "not applicable"]

def merge_criteria(items):
    """One verdict for several model items that share a label; their evidence is pooled"""
    verdicts = {c["verdict"] for c in items}
    return {"criterion": items[0]["criterion"], "verdict": next(v for v in MERGE_ORDER if v in verdicts),
            "evidence_ids": [e for c in items for e in c.get("evidence_ids", [])]}

def first_review(result):
    """A result as it stood before the second check (prior_auth_checker.verify_covered), so one run can be scored
    both with and without it. Results without a second check come back unchanged."""
    criteria = [c | {"verdict": c.get("first_verdict", c["verdict"])} for c in result.get("criteria", [])]
    return result | {"criteria": criteria, "decision": result.get("first_decision", result.get("decision"))}

def score_against_answer_key(result, key):
    """Compares judge_criteria()'s result with a test case's answer key.
    Policy: correct if the selected LCD is one of the key's accepted policies (any contractor's version counts).
    Criteria: each answer-key criterion is matched to the model's by label (see key_criterion); a criterion the model left out counts
    as wrong, except one that only restates another criterion the model did judge (reported, not scored). Items the
    model split one criterion into are merged first (see merge_criteria).
    Evidence: how many of the key's evidence resources the model cited, and whether it cited at least one.
    Extra criteria the model judged but the key doesn't list are reported, not scored.
    Cases scored on policy selection only (no criteria in the key) skip the decision and criteria."""
    score = {
        "case_id": key["case_id"],
        "policy": {"selected": result["selected_policy"], "accepted": key["accepted_policies"],
                   "correct": result["selected_policy"] in key["accepted_policies"]},
    }
    if not key["criteria"]:
        return score

    grouped = {}
    for c in result["criteria"]:
        grouped.setdefault(key_criterion(c, key["criteria"]), []).append(c)
    by_label = {label: items[0] if len(items) == 1 else merge_criteria(items) for label, items in grouped.items()}
    judged = set(by_label)
    criteria, omitted_restatements = [], []
    for cid, expected in key["criteria"].items():
        got = by_label.pop(cid, None)
        if got is None and matching_id(expected.get("restates", ""), key["criteria"]) in judged:
            omitted_restatements.append(cid)
            continue
        cited = set(got.get("evidence_ids", [])) if got else set()
        criteria.append({
            "criterion": cid,
            "expected": expected["verdict"],
            "got": got["verdict"] if got else "missing",
            "correct": bool(got) and got["verdict"] == expected["verdict"],
            "evidence_expected": len(expected["evidence"]),
            "evidence_cited": len(cited & set(expected["evidence"])),
        })
    score["decision"] = {"expected": key["expected_decision"], "got": result["decision"],
                         "correct": result["decision"] == key["expected_decision"]}
    score["criteria"] = criteria
    score["criteria_correct"] = sum(c["correct"] for c in criteria)
    score["omitted_restatements"] = omitted_restatements
    score["extra_criteria"] = [{"criterion": c["criterion"], "verdict": c["verdict"]} for c in by_label.values()]
    return score

def print_case(score):
    policy = score["policy"]
    line = f"{score['case_id']}  policy {policy['selected']:7} {'OK' if policy['correct'] else 'WRONG (accepted: ' + ', '.join(policy['accepted']) + ')'}"
    if "decision" not in score:
        print(line + "  (scored on policy selection only)")
        return
    decision = score["decision"]
    print(f"{line}  decision {decision['got']!r} {'OK' if decision['correct'] else 'WRONG, expected ' + repr(decision['expected'])}"
          f"  criteria {score['criteria_correct']}/{len(score['criteria'])}")
    for c in score["criteria"]:
        if not c["correct"]:
            print(f"    {c['criterion']}: got {c['got']!r}, expected {c['expected']!r}")
    for c in score["extra_criteria"]:
        print(f"    (extra, not scored) {c['criterion']}: {c['verdict']}")
    for cid in score["omitted_restatements"]:
        print(f"    (left out, not scored: restates another criterion) {cid}")

def print_summary(scores):
    def rate(hits, total):
        return f"{hits}/{total} ({hits / total:.0%})" if total else "n/a"
    judged = [s for s in scores if "decision" in s]
    criteria = [c for s in judged for c in s["criteria"]]
    print("\nSUMMARY")
    print(f"  Policy selection:  {rate(sum(s['policy']['correct'] for s in scores), len(scores))}")
    print(f"  Decisions:         {rate(sum(s['decision']['correct'] for s in judged), len(judged))}")
    print(f"  Criteria verdicts: {rate(sum(c['correct'] for c in criteria), len(criteria))}")

    #abstention (step 16): when the record lacks evidence, did the model say so instead of guessing?
    should_abstain = [c for c in criteria if c["expected"] == "insufficient information"]
    print(f"  Abstention:        {rate(sum(c['got'] == 'insufficient information' for c in should_abstain), len(should_abstain))}"
          " of 'insufficient' criteria answered 'insufficient'")
    #the costly mistake: claiming a criterion is met when the record has no evidence for it
    guessed_met = [c for c in should_abstain if c["got"] == "met"]
    print(f"  Guessed 'met':     {len(guessed_met)} criteria answered 'met' with no evidence in the record")
    print(f"  Missing criteria:  {sum(c['got'] == 'missing' for c in criteria)} (in the answer key but not in the model's output)")
    print(f"  Extra criteria:    {sum(len(s['extra_criteria']) for s in judged)} (judged but not in the answer key)")
    print(f"  Left out, not scored: {sum(len(s['omitted_restatements']) for s in judged)}"
          " (criteria that only restate one the model judged)")
    evidence = [c for c in criteria if c["correct"] and c["evidence_expected"]]
    #grounded: the verdict rests on at least one right resource; the full count also rewards citing every duplicate
    print(f"  Grounded verdicts: {rate(sum(c['evidence_cited'] > 0 for c in evidence), len(evidence))}"
          " of correct met/not met verdicts cite at least one answer-key resource")
    print(f"  Evidence cited:    {rate(sum(c['evidence_cited'] for c in evidence), sum(c['evidence_expected'] for c in evidence))}"
          " of answer-key evidence, on correct met/not met verdicts")

    confusion = Counter((s["decision"]["expected"], s["decision"]["got"]) for s in judged)
    print("\n  Decisions (expected -> got):")
    for (expected, got), n in sorted(confusion.items()):
        print(f"    {expected:26} -> {got:26} {n}{'' if expected == got else '  <-- wrong'}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Score the prior authorization checker against the test cases.")
    parser.add_argument("case_ids", nargs="*", help="cases to run, e.g. case_001 (default: all)")
    parser.add_argument("--rejudge", action="store_true", help="call the model again even if a saved result exists")
    parser.add_argument("--runs", type=int, default=1, help="judge each case this many times (runs 1..N), to measure variance")
    args = parser.parse_args()

    keys = load_answer_keys(args.case_ids)
    failed = []
    for run in range(1, args.runs + 1):
        if args.runs > 1:
            print(f"\n==== RUN {run} ====")
        scores = []
        for key in keys:
            #a refused, cut-off or failed call skips the case rather than ending the evaluation; it has no saved
            #result, so rerunning the same command judges it again
            try:
                result = get_result(key, args.rejudge, run)
            except (RuntimeError, anthropic.APIError) as error:
                print(f"{key['case_id']}  FAILED, skipped: {error}")
                failed.append(f"run {run} {key['case_id']}")
                continue
            score = score_against_answer_key(result, key)
            print_case(score)
            scores.append(score)
        print_summary(scores)
    if failed:
        print(f"\n{len(failed)} case(s) failed and have no result; run the same command again to retry them: "
              + ", ".join(failed))
    if not args.case_ids:
        #here rather than at the top, since collect_results imports this module
        from collect_results import collect_runs
        from confidence_intervals import print_intervals
        runs, _ = collect_runs(keys)
        print_intervals(runs)

# python evaluate.py                     # every case
# python evaluate.py case_001 case_004   # just these
# python evaluate.py --rejudge case_004  # call the model again even if a saved result exists

