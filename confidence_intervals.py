"""Bootstrap confidence intervals for the evaluation's headline rates. Makes no model calls; analyze_results.py and
evaluate.py print them.

A rate like "decisions 89% correct" comes from one particular set of test cases; another set of cases of the same
kinds would give a somewhat different number. The bootstrap estimates how different, by simulating other sets: draw
as many cases as there are, at random with replacement (so some cases appear twice and some not at all), compute the
rate on that sample, and repeat many times. The middle 95% of those rates is the 95% confidence interval.

Cases are what's resampled, not single judgments: a case's judgments from every run (and its criteria) stay together,
since a case the model gets wrong in all 6 runs is one hard case, not 6 independent mistakes. Resampling judgments
one by one would make the intervals look narrower than they are.

A rate with no errors at all (or nothing but errors) gets a zero-width interval, which doesn't mean it's certain:
with few cases, a rare error may simply not have shown up yet.
"""
import random

RESAMPLES = 10_000

#each rate, counted per judgment, as hits out of a total: decisions are one per case per run, criteria one per
#answer-key criterion per case per run
METRICS = {
    "policy selection": "selected one of the accepted policies",
    "decisions": "decision matches the answer key",
    "criteria": "criterion verdict matches the answer key",
    "false covered": "decision 'covered' when the key says otherwise (share of all decisions)",
    "false met": "criterion 'met' when the key says otherwise (share of all criteria)",
}

def case_tallies(runs):
    """Each case's hits and totals for every metric, summed over the runs. runs maps run number -> (decisions,
    criteria), the rows from collect_results.collect_runs."""
    tallies = {}
    def add(case_id, metric, hit):
        counts = tallies.setdefault(case_id, {m: [0, 0] for m in METRICS})[metric]
        counts[0] += bool(hit)
        counts[1] += 1
    for decisions, criteria in runs.values():
        for d in decisions:
            add(d["case_id"], "policy selection", d["policy_correct"])
            add(d["case_id"], "decisions", d["decision_correct"])
            add(d["case_id"], "false covered", d["predicted_decision"] == "covered" and d["expected_decision"] != "covered")
        for c in criteria:
            add(c["case_id"], "criteria", c["correct"])
            add(c["case_id"], "false met", c["predicted"] == "met" and c["expected"] != "met")
    return tallies

def bootstrap(counts, resamples=RESAMPLES, seed=0):
    """The pooled rate of a list of per-case (hits, total) pairs, and its 95% interval from resampling the cases.
    The seed is fixed so the same results always print the same interval."""
    rng = random.Random(seed)
    rates = []
    for _ in range(resamples):
        sample = rng.choices(counts, k=len(counts))
        rates.append(sum(hits for hits, _ in sample) / sum(total for _, total in sample))
    rates.sort()
    rate = sum(hits for hits, _ in counts) / sum(total for _, total in counts)
    return rate, rates[int(0.025 * resamples)], rates[int(0.975 * resamples) - 1]

def print_intervals(runs):
    tallies = case_tallies(runs)
    print(f"\n  95% confidence intervals (resampling {len(tallies)} cases with all {len(runs)} of their run(s), "
          f"{RESAMPLES:,} times)")
    for metric, meaning in METRICS.items():
        counts = [tuple(t[metric]) for t in tallies.values() if t[metric][1]]
        if not counts:
            continue
        rate, low, high = bootstrap(counts)
        hits, total = sum(h for h, _ in counts), sum(n for _, n in counts)
        print(f"    {metric:17} {rate:6.1%}  ({low:5.1%} to {high:5.1%})  {hits}/{total}: {meaning}")
