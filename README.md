# Healthcare AI Tools

A prior authorization checker that predicts whether Medicare will cover an order, given a patient's FHIR record. It retrieves the governing coverage policy (LCD) from a corpus of about 25 similar sleep-related policies, then judges each of the policy's clinical criteria as met, not met, or insufficient information, citing evidence from the record. When evidence is missing, it says so rather than guessing.

I evaluated it on 83 synthetic test cases built to meet, fail, or omit specific criteria, using one policy for development and a second, held-out policy to test generalization (6 runs per case). Ranges are 95% confidence intervals (see Method):

| | Development (PAP, L33718) | Held-out (HGNS, L38307) |
|---|---|---|
| Policy selection | 97% (91–100%) | 100% (100–100%) |
| Decision accuracy | 82% (70–93%) | 88% (81–93%) |
| Criterion accuracy | 90% (83–95%) | 96% (95–97%) |
| False "covered" decisions | 5.0% (12/240; 0.4–10.8%) | 1.9% (5/258; 0.0–5.0%) |

The development set includes 12 borderline cases built to sit at the edges of the policy's thresholds. All 12 false "covered" decisions on it come from 4 cases whose correct answer depends on an ambiguous rule (see Results).

**Live demo:** [healthcare.williamkwako.com](https://healthcare.williamkwako.com) (synthetic data only; results precomputed).

# Background

### Medicare

Medicare is a federal health insurance program for people at least 65 years old, and for younger people with certain disabilities.

### FHIR files

Fast Healthcare Interoperability Resources (FHIR) is a standard applied to files; each patient file is an FHIR bundle of resources and includes data like Patient (personal information), Observation (lab results), and Encounters (doctor visits). The files use json format, which makes them computationally easy to parse.

### LCD files

An order is only covered under Medicare if certain criteria are met. For example, a CPAP device is covered only if a sleep test shows an AHI of at least 15, or 5–14 with symptoms such as daytime sleepiness or hypertension. Coverage criteria come from national coverage determinations (NCDs) or, more often, from local coverage determinations (LCDs). Typically, items do not have any NCDs and only have local coverage determinations (LCDs), created by local contractors, Medicare Administrative Contractors (MACs), who specify requirements in their own local jurisdiction. LCDs must yield to NCDs and cannot override them.

# Scope

The tool checks one thing: whether a patient's record supports the clinical criteria in the Medicare policy that governs an order. It is decision support for whoever prepares a coverage request, not a coverage determination.

It does not check administrative requirements (see Design for why):
- whether the provider or supplier is enrolled in Medicare, credentialed or accredited
- whether the device is FDA-approved
- the place of service, billing codes and modifiers
- whether the claim and its documentation meet Medicare's billing rules

These live in other systems and aren't typically in a patient's chart. Provider enrollment and accreditation are in Medicare's enrollment and credentialing databases, device approval is in FDA records, and the place of service, codes and modifiers are on the claim, which billing staff fill in. Payers check them mostly with automated lookups and claim edits, while nurse reviewers or medical directors read the clinical documentation against the policy's criteria. That clinical review is the judgment-heavy part, and it's the part this tool does.

Other limits on scope:
- **Medicare only.** The tool uses Medicare LCDs, not the policies of Medicare Advantage or commercial plans, and only those in a fixed corpus of about 25 sleep-related LCDs.
- **Synthetic data only.** It was built and tested on Synthea patients, and the web app is not set up to handle real patient records (PHI).
- **Not reviewed by a clinician.** Neither the tool's outputs nor the answer keys used to evaluate it were checked by a clinician or coding professional (see Limitations).
- **Restricted uploads.** The deployed site only runs on five synthetic demo patients, with results computed ahead of time. Additionally, uploads are turned off completely, to prevent PHI from accidentally being uploaded.

# Architecture

There are several different levels of architecture:
1. Offline: `cms_data_retrieval.py` -> provides data and LCD info -> `policy_store.py` -> stored in Chroma
2. Per request: FastAPI form (main.py) with FHIR file + order code inputs. Then:
    - summarize_fhir_record: compact, tagged patient summary (last 2 years)
    - Similarity search in Chroma for the order code + description → top 3 distinct policies retrieved, with their matching passages
    - Haiku call 1 (low effort): pick the governing LCD, or "none" from the top 3 retrieved policies
    - Haiku call 2 (high effort): extracts the criteria from the governing LCD (made once per policy and order, then reused from `data/extracted_criteria/`)
    - Haiku call 3 (high effort): full LCD text + extracted criteria + patient summary -> for each criterion, the requirements checked, a verdict and evidence, and the overall decision; then code double-checks each "met" against those requirements
    - results page: each verdict with its evidence and the requirements checked
3. Evaluation: `build_cases.py` -> builds patient files + answer keys -> `evaluate.py` -> produces raw json results ->  `analyze_results.py`

A few notes on these:
- Policy selection only sees retrieved Chroma DB chunks, whereas judging sees the full LCD. Passages are enough to tell policies apart, but judging requires the full context.
- Evaluation results are saved per pipeline version (`data/eval_results/<model>/<version>/`), so earlier versions can still be analyzed and compared. Results are reused while the model, prompts, and schema are unchanged.
- I don't use a fallback model. If a different model answered some cases, it would confound the evaluation.

# Deployment

The demo runs on an Azure virtual machine (Ubuntu Linux):

- **nginx** receives web traffic and forwards it to the app, and serves HTTPS with a free Let's Encrypt certificate (renewed automatically by certbot).
- **gunicorn** runs the FastAPI app with uvicorn workers.
- **systemd** keeps the app running and restarts it after crashes or reboots.
- **DNS** is managed through Cloudflare, with the app on its own subdomain.
- **GitHub Actions** runs the pytest suite on every push.

The deployed site never calls the model. Demo results are computed ahead of time, so the server doesn't hold an API key at all, and visitors can't run up costs. Uploads are disabled, so no real patient data can reach the server. Each request is logged to an SQLite database for monitoring (no patient identifiers).

# Design

The prior auth tool predicts coverage through a five-step process:
1. **Select a patient FHIR file and order for coverage prediction.** A user uploads an FHIR file and inputs an order on the web app (currently, only a demo is available on the live site, which uses five preselected patients).
2. **Select the right policy (LCD).** The code's official description is looked up in the LCDs' code lists (`order_codes.json`), and the search query is the code plus that description. The Chroma vector store is searched with this query and returns the top 3 best-matching distinct policies. Haiku can also answer "none" in case we don't find a match. The LCD corpus holds about 25 sleep-related LCDs that share vocabulary (PAP, sleep studies, HGNS, etc.) that make this a meaningful test of policy selection.
3. **Extract the policy's criteria.** The full LCD text and the order (its code and description) are sent to Haiku, which turns the policy into the checklist a reviewer would use for that order. It names each criterion with the policy's own labels (such as "I.B"), keeps a requirement that can be met in alternative ways ("either 1 or 2") as one criterion, and splits a list where every condition must hold (or a list of exclusions) into one criterion per condition, each linked back to the requirement it came from. Administrative requirements are returned in a separate list and not judged. Haiku's answer is JSON in a fixed schema, and it's saved and reused for that policy and order, so every patient is judged against the same checklist. It is extracted again only when the model, the prompt, the policy text or the order changes.
4. **Predict order coverage.** The full LCD text, the extracted criteria, and a summary of the FHIR record are sent to Haiku, and I ask Haiku to determine if each criterion is met, not met, or if there's insufficient information to tell, based on provided patient data. A criterion that only applies to some patients (such as a rule for patients who already had a device) can also be judged "not applicable", and is then left out of the decision. Before each verdict, Haiku lists the criterion's requirements and marks each one yes, no, or unknown from the record. For example, I.B can be met in two ways: an AHI of at least 15, or an AHI of 5–14 plus symptoms, so Haiku marks the requirements of each way. Haiku's verdicts almost always follow its own marks, but as a safety net, the code double-checks every "met": it stands only if at least one way of meeting the criterion has all its requirements marked "yes". Otherwise, it becomes "insufficient information". Haiku then gives the overall decision: if all applicable criteria are met, the order is covered; if any criteria are not met, the order is denied; otherwise (nothing not met, but at least one criterion lacks evidence), insufficient information.
5. **Display the information.** Last, I display each criterion to the user and its individual decision, along with evidence for each decision from the patient file and the requirements Haiku checked. The administrative requirements are listed separately as not judged.

LCDs mix two kinds of requirements: clinical requirements and administrative requirements. Clinical requirements are about the patient and their care, and things a medical record documents: the AHI on a sleep study, BMI, whether CPAP was tried. Administrative requirements are about the providers, facilities, devices, paperwork, provider approval and accreditation, how the claim is billed, etc. A patient's chart doesn't record these, so a tool reading only the chart could never judge them, and would answer "insufficient information" for every patient.

The extraction prompt therefore tells the model to set administrative requirements aside (provider and facility credentials, accreditation or enrollment; place of service; regulatory status of devices or tests; billing, ordering and claim documentation rules) while keeping requirements about what the patient received, such as what kind of test was done and who ordered it, which are clinical. The answer keys leave out the same requirements.

# Evaluation

The goal of the evaluation step is to determine prediction accuracy. I discuss both the evaluation method, and the process of selecting which LCDs to test.

### Method
The evaluation method consists of several steps:
1. **Obtaining test patient data.** I use Synthea (https://synthea.mitre.org/) to generate fake patient data for testing.
2. **Modify patient files so criteria are explicitly met or unmet.** I add encounters, labs, and other resources to Synthea patient files to test the prior auth prediction pipeline. At the same time, I record each modification in "answer key" files, which are later compared against model prediction to calculate accuracy. This way, I know exactly which modifications have been made and what the ground truth is for each patient.
3. **Run the tool and compare its output with the answer key.** At the same time, I keep track of several variables, including how often the right policy is selected, how often the model predicts the correct decision, and how often the model cites sufficient evidence for its determination. Note that for decision accuracy, I split each accuracy metric into its own permutation of expectation/prediction. For example, how often the model selected "covered" when the answer was "denied" is a separate metric from how often the model selected "insufficient" when the answer was "covered", and so on.

Each test case starts from a fully qualifying patient and changes one thing. In cases.py, a case is a base Synthea patient plus the settings ("levers") that differ from the defaults, and the defaults describe a patient who meets every criterion. For example, case_044 is a qualifying HGNS patient except that no shared decision making is documented (one criterion lacks evidence, so the expected decision is insufficient information). Because most cases change a single lever, a wrong answer points to one criterion. A few cases change two levers on purpose, to check that verdicts combine correctly. For example, one "not met" plus one "insufficient" should still be "denied".

Most levers have three kinds of setting: one that meets the criterion, one that fails it (the record shows something that breaks the rule), and one that leaves it out (the record says nothing, so the correct verdict is "insufficient information"). Boundary values are tested too. For example, if a criterion requires AHI >= 15, we select AHI exactly equal to 15.

The answer key is computed from the settings that modify patient records, so the ground truth is known by construction. Before any model sees a case, a validation step checks that the record is consistent and that every piece of evidence the key requires appears in the patient summary the model receives. Base patients that already have a condition affecting a criterion (heart failure for HGNS, for example) are rejected.

**Confidence intervals.** Every case is run 6 times, but the runs aren't independent evidence: they're the same case judged again, so a flaw in one case repeats in every run. To account for this, ranges are 95% confidence intervals from a cluster bootstrap (`confidence_intervals.py`). The cases are resampled with replacement 10,000 times, each one bringing all of its runs and criteria, and the range is the middle 95% of the resampled rates. When two pipeline versions are compared, I use a paired bootstrap instead: both versions ran the same cases, so each resample takes the same cases for both and measures the difference, which removes the case-to-case variation they share. For these paired confidence intervals, a difference whose range excludes zero means I'd expect these results to be real effects on different samples.

### LCD Selection

I use order E0601 (continuous positive airway pressure device coverage for obstructive sleep apnea) for the development set, and 64582 (implantation of hypoglossal nerve neurostimulator system) for the held-out set. I create a couple dozen patient examples with varying qualifications for both orders. Then, I tune the prompt to increase its accuracy across the development set, then run the evaluation on the held-out set with minimal changes to determine generalizable accuracy.

After the first run on the held-out set, a few changes were made, as policy selection failed on 15 of the 17 cases. None of the modifications affect criterion judging. Changes on the held-out set included:
1. Changing test cases to only include patients with Medicare
2. Allowing regional versions of the same policy to be interchangeable
3. Fixing a label-matching bug in scoring, found after seeing the held-out results

In addition to the above changes, I created 26 additional test cases for better coverage.

Later, I added 12 borderline cases to the development set (case_073 to case_084). Most of the original cases sit clearly inside or outside each rule, so they say little about the hardest situation for a reviewer: a patient right at a cut-off, where one misread number flips the answer. The development set's false covers had also come from exactly this kind of case (case_008), so I wanted more of them to measure whether changes to the pipeline actually reduced those errors. All 12 test criterion I.B, which requires a sleep test showing enough breathing interruptions per hour (the AHI). Each case sits just on one side of one of its cut-offs. This brings the totals to 41 cases for L33718 and 43 for L38307.

### Pipeline versions

I improved the pipeline in steps, re-running the full evaluation (6 runs per case) after each:

1. **two-call:** the first LLM call selects the policy, and the second judges the criteria
2. **three-call:** the first LLM call selects the policy, the second extracts criteria from the policy (and caches the result), and the third judges the criteria
3. **elements (current):** the same 3 calls as above, but the third call differs: the judge lists each criterion's requirements and whether each is satisfied before giving a verdict, with a small code check as a safety net (step 4 of Design).

I also tried a fourth pipeline which included an occasional fourth call (in an attempt to reduce false "covered" decisions), which occurred when the overall decision was "covered". However, I switched this off because accuracy plummeted. See "The second check" results below.

**Table 1: pipeline versions compared** (6 runs per case pooled; false covers as a share of all decisions)

| | two-call | three-call | elements |
|---|---|---|---|
| Decision accuracy, original 71 cases (both policies) | 88.5% | 89.7% | 86.6% |
| Criterion accuracy, original 71 cases (both policies) | 95.6% | 95.6% | 94.4% |
| False covers, original 71 cases (both policies) | 3.3% | 3.5% | 2.3% |
| Decision accuracy, 12 borderline cases (development only) | not run | 75.0% | 75.0% |
| False covers, 12 borderline cases (development only) | not run | 18.1% | 9.7% |
| Decision accuracy, all 83 cases (both policies) | not run | 87.6% | 84.9% |
| False covers, all 83 cases (both policies) | not run | 5.6% | 3.4% |

The original 71 cases are 28 development (L33718) and 43 held-out (L38307) cases; the 12 borderline cases are all development cases. The two-call version was evaluated before the borderline cases existed, so it's compared only on the original 71. Results for each policy separately are in Table 2.

Paired comparisons on the same 83 cases, elements minus three-call:

| | Change | 95% interval |
|---|---|---|
| False covers | −2.2 points | −4.0 to −0.6 |
| False "met" criteria | −0.6 points | −1.1 to −0.2 |
| Decision accuracy | −2.6 points | −5.8 to +0.2 |
| Criterion accuracy | −1.3 points | −2.4 to −0.2 |

Element checking reduced the costliest errors, false covers, and the reduction holds up since its range is below zero. Decision accuracy fell slightly, but its range includes zero, so I can't rule out that it's noise. Of the 13 decisions lost, 6 are case_006, where element checking exposed a flaw in the case itself (see Limitations). Moving extraction to its own call (two-call to three-call) made no measurable difference on any metric; its benefit is that every patient is judged against the same, inspectable checklist.

### Results

#### Headline numbers

The results below are for the current pipeline (elements). Every test case was run 6 times, and each run of a case counts as one judgment. L33718's 40 scored cases give 240 judged decisions, and L38307's 43 cases give 258. Table 2 pools all runs, and its rows mean:

- **Policy selection:** how often the model picked the right LCD. Any contractor's version of the policy counts.
- **Decision accuracy:** how often the final decision (covered, denied or insufficient information) matched the answer key.
- **Criterion accuracy:** how often a single criterion's verdict matched the answer key.
- **False covers:** judgments where the model said "covered" but the answer key said "denied" or "insufficient information". This is the costliest error.
- **Unstable cases:** cases whose decision was not the same in all 6 runs.

**Table 2: headline results, elements pipeline, 6 runs pooled** (95% confidence intervals in brackets)

| | L33718 (development: PAP) | L38307 (held-out: HGNS) |
|---|---|---|
| Policy selection | 232/240: 96.7% (90.8–100%) | 258/258: 100% (100–100%) |
| Decision accuracy | 82.1% (70.4–92.5%) | 87.6% (80.6–93.4%) |
| Criterion accuracy | 89.7% (83.2–94.9%) | 96.3% (95.4–97.1%) |
| False covers | 12/240: 5.0% (0.4–10.8%), from four cases | 5/258: 1.9% (0.0–5.0%), from two cases |
| Unstable cases | 8 of 40 | 13 of 43 |

Split into the original and borderline cases, L33718's 28 original cases had 85.1% decision accuracy (72.6–95.2%) and 3.0% false covers, and the 12 borderline cases had 75.0% (50.0–100%) and 9.7%. The borderline cases were built to be hard, so they pull the development numbers down.

Table 3 breaks the pooled numbers out by run, to show how consistent the model is from one run to the next. Each run judges every case once. One case changing its answer moves L33718's accuracy by about 2.5 points, and L38307's by about 2.3.

**Table 3: results by run** (from `python analyze_results.py`)

| Run | L33718 decisions | L33718 criteria | L33718 false covers | L38307 decisions | L38307 criteria | L38307 false covers |
|---|---|---|---|---|---|---|
| 1 | 80% | 89% | 2 | 91% | 97% | 0 |
| 2 | 80% | 90% | 2 | 86% | 96% | 1 |
| 3 | 85% | 90% | 1 | 88% | 96% | 1 |
| 4 | 85% | 91% | 2 | 88% | 97% | 2 |
| 5 | 80% | 89% | 2 | 88% | 97% | 1 |
| 6 | 82% | 90% | 3 | 84% | 95% | 0 |
| **Mean** | **82%** | **90%** | **2.0** | **88%** | **96%** | **0.8** |

Figure 1 displays two confusion matrices for the development set data (PAP devices for sleep apnea, LCD L33718). The expected decision is on the rows, and the model's prediction is on the columns. The left-most confusion matrix represents decisions (covered/denied/insufficient for an *order*), and the middle matrix represents criterion verdicts (met/not met/insufficient for a *criterion*). LCDs contain several criteria that make up a decision for an order, and I display decision selection separately for orders and criteria. The right-most chart shows each criterion's accuracy. The figures come from the runs with the second check, scored as they stood before it, which is the elements pipeline (hence "before the second check" in their titles).

The diagonals display correctly-predicted selection. Covered accuracy was 86% (when covered was expected, the model predicted covered in 86% of cases), denied accuracy was 90%, and insufficient accuracy was 69%. The model struggles the most with expected "insufficient information", and all 24 of those errors are the four cases where the policy's minimum number of events for short sleep tests can be read two ways (case_008, case_073, case_075 and case_076; see Limitations #5). On these, the model picked one reading or the other, answering "covered" 12 times and "denied" 12 times, rather than saying the rule is ambiguous. Predicting covered when the expected is denied or insufficient is the most costly mistake, as telling a patient their order is covered when insurance denies could lead to fees the patient wasn't expecting. All 12 of L33718's false covers come from these four cases.

![Figure 1: confusion matrices for development set](data/eval_results/claude-haiku-5-5/elements-verifier-2/figures/L33718_first_review.png)

The criteria verdict confusion matrix adds a fourth column for "missing" information. This occurs when the model's output had no verdict that could be matched to that checklist criterion, usually because it labeled or numbered the criteria differently. There is no corresponding row because I never expect to receive a missing prediction. The results across the criteria verdict matrix: 94% "met" accuracy, 83% "not met" accuracy, and 64% insufficient accuracy. Like the decision matrix, "insufficient" had the lowest accuracy, for the same reason. The remaining decision errors are mostly two cases: case_006, a builder flaw (see Limitations), and case_020, a patient with COPD rather than sleep apnea, where the model answered "insufficient information" instead of "denied" in all 6 runs.

In Figure 2, I display data relating to the held-out set's model selection (implantation of hypoglossal nerve neurostimulator system, LCD L38307). For decisions, the model achieves 70% accuracy on covered selections, 100% on denied and 92% on insufficient. For individual criteria, it achieves 96% accuracy on "met", 100% on "not met", and 94% on "insufficient". The held-out set had no denied-predicted-as-covered errors, and only 5 insufficient-predicted-as-covered errors.

![Figure 2: confusion matrices for held-out set](data/eval_results/claude-haiku-5-5/elements-verifier-2/figures/L38307_first_review.png)

Accuracy varies across LCDs. Overall, decisions were 82% vs 88% and criteria 90% vs 96%, but the development set now includes the deliberately hard borderline cases. What differs is where the errors fall. L33718 misses are mostly the ambiguous-rule cases, while L38307's misses are mostly covered predicted as insufficient or denied. Predicting "insufficient" is safe, which is preferable to committing in either direction due to uncertainty, but can decrease accuracy. Most of L38307's errors trace back to a few specific causes:
- **False covers.** All 5 come from case_044 (3 runs) and case_068 (2 runs). Criterion CI.6 requires both CPAP intolerance and documented shared decision making about other treatments. The records show the intolerance but leave out the shared decision making, so the expected verdict is "insufficient information". The model sometimes judged CI.6 met on the intolerance alone, and when it also judged every other criterion met, it predicted "covered".
- **Covered predicted as denied.** All 6 are case_047, in every run. This is a flaw in the answer key rather than a model error (see Limitations).
- **Covered predicted as insufficient.** 21 judgments, spread over 11 cases. Most involve criterion CI.8 (17 of the criteria behind them), which requires that the patient have no complete concentric collapse on a drug-induced sleep endoscopy (DISE). The model often asked for more detail about the DISE findings than the record gives. Two of the 21 are case_032, whose record has a builder flaw (see Limitations).

#### The second check

I also tested a fourth model call: when the decision is "covered", a second reviewer re-checks each "met" criterion against the record and the first review's requirements, and can only make verdicts stricter. Its goal was to catch the remaining false covers. Over 6 runs on all 83 cases, it removed 7 of the 17 false covers, but it also overturned about 48 correct "covered" decisions, mostly by asking for evidence the policy doesn't require.

| | elements | elements + second check |
|---|---|---|
| Decision accuracy | 84.9% | 75.3% |
| Criterion accuracy | 93.8% | 92.0% |
| False covers | 3.4% | 2.0% |
| False "met" criteria | 0.8% | 0.6% |

The paired difference in decision accuracy was −9.6 points (−15.7 to −4.0), and in false covers −1.4 points (−3.0 to −0.2). With Haiku, the second check costs far more correct decisions than it saves, so it's switched off (`SECOND_CHECK` in `prior_auth_checker.py`). It's kept in the code to try with a stronger model. Its prompt was revised once after seeing the first run's results, on both policies, so its numbers aren't a clean held-out test.

# Limitations
There are several limitations to this study:
1. **Model usage.** I use Anthropic's Claude Haiku model, designed for quick everyday tasks, to minimize cost. Even with this inexpensive model, each decision takes ~30 seconds of compute time, and costs several cents. Spot tests are cheap, but more robust comparisons that query Haiku hundreds of times cost a few dollars each. Claude Opus may achieve a higher accuracy and make fewer critical errors, but with a restrictive budget, large-scale assessments aren't feasible.
2. **Amount of Data.** As mentioned earlier, I created 41 test cases for L33718, and 43 test cases for L38307, and ran every case 6 times. The 6 runs show how consistent the model is, but they aren't 6 times as much data, they're the same 83 scored cases judged repeatedly. So a flaw in one case (like case_047's, see #5) repeats in every run. The pooled totals in Table 2 (240 and 258 judged decisions) therefore overstate how much independent evidence there is. The number of distinct cases is the better measure of sample size. The confidence intervals account for this by resampling whole cases, which is why they're wide: decision accuracy on L33718 could plausibly be anywhere from 70% to 93%. This is enough for a small-scale analysis, but ideally there would be two or three times as many cases. With so few, the conclusions I can draw from the analysis are limited, and a few cases can move the results noticeably.
3. **Using fake patient data.** Synthea's patient data is clean. Encounters, lab results, and patient information are all present and accounted for, and do not perfectly mimic what a real patient FHIR file would look like. Healthcare in real-world scenarios is messy: registration cannot obtain patient information, family histories are sparse, patients unintentionally miss symptom details, and incorrect information is occasionally sent to payers. The models' predictions may be higher than they would in a real-world scenario due to the availability and presence of information. 
4. **Some decision errors are costly.** When a decision of "denied" is expected but the model predicts "covered," the outcomes can be disastrous for patients, since they may owe fees that they didn't expect.
5. **Answer keys without independent review.** The answer keys are computed by code that I wrote with the help of an AI coding assistant (Claude Code). No second person, and no one with clinical or coding expertise, checked them against the LCDs. Because the assistant and the model under test are both Claude models, they may share blind spots: an LCD reading that both get wrong would score as correct. Three mistakes surfaced in the results, and I left each case and its answer key unchanged rather than fixing them after seeing the results, so they count as errors in the tables:
    - **case_047.** Before building a case, the builder rejects base patients whose record already contains a possible contraindication, so that every contraindication in a case is one I added on purpose. That check looks for "pulmonary hypertension" but not ordinary hypertension. L38307 counts uncontrolled hypertension despite medication as a contraindication (Lim.3). case_047's base patient has hypertension on lisinopril, with readings of 138/107 and 136/104. The builder let this patient through, added a note saying blood pressure was controlled, and the answer key expected "covered". The model read the actual readings, saw that they contradict the note, and answered "denied" in every run, which is arguably correct.
    - **case_006.** The builder records the number of breathing events as the AHI times the hours slept, rounded. For an AHI of exactly 5 over 6.5 hours, that's 32.5, which Python rounds down to 32, so the record's own figures give an AHI of 4.92. The answer key expected "covered" (AHI 5 meets the threshold). With element checking, which tells the model to compare numbers exactly, the model recomputed the AHI from the event count and answered "denied" in all 6 runs, which is arguably correct. Earlier pipeline versions accepted the stated AHI of 5.
    - **case_032.** The builder sets a BMI of 34.9 without adding a matching weight, so the patient's BMI jumps from 23.9 to 34.9 in eight months. The model sometimes questioned this and answered "insufficient information".

    One answer key rule was also changed after seeing results. For a recording under 2 hours, L33718 requires "≥30 events without symptoms or ≥10 events with symptoms". For a patient with symptoms and an AHI of 15 or more, it's unclear whether 10 events are enough, or whether the AHI-15 path needs 30 regardless. Originally, the answer key read it the strict way ("not met"). After seeing the model's results on case_008, I decided both readings are defensible and changed the key to "insufficient information" for this situation. This re-keyed case_008 (which predates the borderline batch) and three borderline cases (case_073, case_075 and case_076). All results in this README, including those of earlier pipeline versions, are scored against the current keys.
6. **Held-out results influenced some design choices.** L38307 is meant to test generalization, so ideally nothing would be tuned on it. In practice, the policy selection fixes (see LCD Selection) came after its first run, and its results were among those I looked at when revising the second check's prompt (now switched off). I never tuned the judging prompts to L38307's cases, but its numbers are not a perfectly clean held-out test.
7. **Incorrect order selection.** On an untested order (E0471), the model sometimes selected an order already in the patient's record instead of the user-entered policy (picked an HGNS policy for a bi-level device).

# Future Work
1. **More and reviewed test cases:** two to three times as many cases, with answer keys reviewed by someone with clinical or coding expertise, a fix for the builder flaws above, and a new held-out policy that has never influenced the design.
2. **Reducing false covers:** most remaining ones come from a rule that can be read two ways (L33718's minimum number of events on short sleep tests), where the model picks a reading instead of flagging the ambiguity, and one compound criterion where the model accepted half of the required evidence (CI.6).
3. **Model comparison:** compare Haiku with larger models on accuracy, false covers, and cost, including a stronger model for the second check.
4. **More policies:** extend beyond the two evaluated policies, and use the patient's region to choose between contractors' versions of the same policy.
5. **A monitoring dashboard** built on the request logs.
6. **Finishing the 835 structure and balance checker.**

# What's not in this repository
Some data is excluded from the repo, either for licensing or because it can be regenerated:

- **LCD documents and the Chroma vector store.** Medicare's coverage policies include CPT procedure codes, which are copyrighted by the American Medical Association and licensed for personal use only. Accessing them through CMS's API requires accepting that license, so I don't redistribute them. `cms_data_retrieval.py` downloads and cleans them, and `policy_store.py` rebuilds the vector store.
- **Synthea patient files.** The base patients come from Synthea's pre-generated sample data (FHIR R4). The test patients built from them are large (over 200 MB) and are regenerated by `build_cases.py` from `cases.py`, which is committed.
- **The monitoring database and API keys,** which are specific to the deployment.

# Code Overview
data folder: contains fake patient files (not on GitHub), LCD documents, extracted criteria, evaluation results (one folder per pipeline version), and the Chroma vector store (some not on GitHub; see “What’s not in this repository”)

.github folder: Contains automated workflow actions (tests via pytest) that run on pushing to GitHub.

`cases.py`: Contains patient cases that will be built out by `build_cases.py`. Contains only data, no logic.

`build_cases.py`: For each test case in `cases.py`, picks the policy family module (PAP or HGNS), then builds and validates the patient.

`hgns_cases.py`/`pap_cases.py`: The policy-specific part of building test cases: details what to add to the record, and the correct verdict for each criterion.

`record_builder.py`: Contains tools that assist with test patient building, like copying patient files, adding FHIR resources, saving records, validation, etc.

`cms_data_retrieval.py`: Uses CMS's RESTful API to download and clean raw LCD files.

`collect_results.py`: Collects the saved eval results into two flat tables of answer key vs prediction for easier analysis.

`denial_validator.py`: Performs structure and balance checks against 835s (remittance files).

`evaluate.py`: Evaluates the prior authorization pipeline's functionality, which is split into four categories: policy selection (LCD file selection), decisions (covered/denied/insufficient information determination), criteria verdicts (individual criterion verdicts as part of a policy), and evidence cited (referencing the correct part of the patient record's resources for each determination). Each patient case holds its ground truth in an answer key; categories are reported as the percentage the model's verdict matched the answer key's values.

`analyze_results.py`: Analyzes stored json results from evaluation runs, and produces a confusion matrix of results and confidence intervals. `--version` analyzes an earlier pipeline version's results, and `--first-review` scores results as they stood before the second check.

`confidence_intervals.py`: Computes the 95% cluster-bootstrap confidence intervals for the headline rates.

`main.py`: Contains FastAPI code for running the website.

`policy_store.py`: Turns cleaned LCD files into chunks with ids and metadata for Chroma (for the later policy retrieval step).

`prior_auth_checker.py`: Builds the patient summary, retrieves policy passages, selects the LCD, extracts its criteria, and judges the order's criteria.

`demo.py`: Builds a demo for the website. Contains 5 demo patients and 5 orders to pick from. It runs every patient/order combination ahead of time and saves the results to data/demo/ so the deployed site never calls the model (saves tokens and prevents PHI from accidentally being revealed).

`monitoring.py`: Logs each request to an SQLite3 db (de-identified patient information).

`analyze_monitoring.py`: Summarizes the monitoring database, with helper functions for looking at wrong decisions, wrong criteria, and feedback.

# Appendix

### 835 structure and balance checker

An 835 is the X12 electronic remittance advice. It explains a payment (but it itself is not a payment), including paid amounts, adjustments, and denials, and contains payer, patient, and payment information. It may include partial or full denials as well.
- in progress
