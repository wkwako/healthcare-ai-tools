"""Reads the web app's monitoring database (see monitoring.py) for analysis. Makes no model calls.

    python analyze_monitoring.py   #prints a summary of the logged requests and model calls

Each function returns a pandas DataFrame, for a closer look in a notebook or the Python shell:

    from analyze_monitoring import *
    wrong_decisions()                       #test-case requests whose decision didn't match the answer key
    wrong_criteria().criterion.value_counts()   #which criteria the model gets wrong most often
    feedback("incorrect")                   #requests a user said were wrong
    verdicts()                              #every judged criterion, for any upload
    warnings()                              #every validation warning
    llm_calls("evaluation")                 #every logged model call from evaluation runs, with its cost
    checks("evaluation")                    #the same, totalled per prior auth check
"""
import json
from contextlib import closing

import pandas as pd

import monitoring

#columns saved as JSON text (see monitoring.log_request), turned back into lists when loaded
JSON_COLUMNS = ["validation_errors", "validation_warnings", "candidates", "criteria", "scored_criteria"]

#USD per million tokens. Cost is worked out when analyzing rather than saved with each call, so a price change only
#needs an edit here. Claude Haiku 5.5 charges more for prompts over 100K tokens ("long_" prices).
PRICES = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "long_input": 0.50, "long_output": 2.50},
    "claude-opus-5-5": {"input": 4.00, "output": 20.00},
}
LONG_PROMPT_TOKENS = 100_000

def call_cost(model, input_tokens, output_tokens, cache_creation_input_tokens=0, cache_read_input_tokens=0):
    """One model call's cost in USD"""
    if model not in PRICES:
        raise KeyError(f"No price for {model}: add it to PRICES")
    #the pipeline doesn't use prompt caching; if it starts to, cache writes and reads need their own prices here
    if cache_creation_input_tokens or cache_read_input_tokens:
        raise ValueError("This call used prompt caching, which PRICES doesn't price yet")
    prices = PRICES[model]
    long_prompt = input_tokens > LONG_PROMPT_TOKENS and "long_input" in prices
    input_price, output_price = ((prices["long_input"], prices["long_output"]) if long_prompt
                                 else (prices["input"], prices["output"]))
    return (input_tokens * input_price + output_tokens * output_price) / 1_000_000

def llm_calls(source=None):
    """Every logged model call, oldest first, with its cost, optionally only one source ("evaluation", "demo" or
    "website")"""
    sql, params = "SELECT * FROM llm_calls", []
    if source:
        sql, params = sql + " WHERE source = ?", [source]
    with closing(monitoring.connect()) as conn:
        df = pd.read_sql_query(sql + " ORDER BY id", conn, params=params)
    df["created_at"] = pd.to_datetime(df["created_at"])
    cache_columns = ["cache_creation_input_tokens", "cache_read_input_tokens"]
    df[cache_columns] = df[cache_columns].fillna(0).astype(int)
    df["cost"] = [call_cost(row.model_name, row.input_tokens, row.output_tokens,
                            row.cache_creation_input_tokens, row.cache_read_input_tokens)
                  for row in df.itertuples()]
    return df

def checks(source=None):
    """One row per prior auth check (its model calls, by request_id): calls made, total tokens, time spent waiting
    on the model and cost. The time leaves out retrieval and summarizing, which happen outside the model calls."""
    df = llm_calls(source)
    return df.groupby("request_id", sort=False).agg(
        source=("source", "first"), run_id=("run_id", "first"), case_id=("case_id", "first"),
        pipeline_version=("pipeline_version", "first"), model_name=("model_name", "first"), calls=("id", "count"),
        input_tokens=("input_tokens", "sum"),
        output_tokens=("output_tokens", "sum"), latency_seconds=("latency_seconds", "sum"), cost=("cost", "sum"),
    ).reset_index()

def load_requests(status=None, since=None):
    """Every logged request, newest first, optionally only one status ("ok", "invalid order", "invalid record",
    "failed") or only those on or after a date ("2026-11-01")"""
    sql, params = "SELECT * FROM requests WHERE 1 = 1", []
    if status:
        sql, params = sql + " AND status = ?", params + [status]
    if since:
        sql, params = sql + " AND created_at >= ?", params + [since]
    with closing(monitoring.connect()) as conn:
        df = pd.read_sql_query(sql + " ORDER BY id DESC", conn, params=params)
    for column in JSON_COLUMNS:
        #an empty value is read as NaN, not None, so check for text instead
        df[column] = df[column].map(lambda text: json.loads(text) if isinstance(text, str) else [])
    df["created_at"] = pd.to_datetime(df["created_at"])
    return df

def explode(df, column, keep):
    """One row per item of a JSON list column (items that are dicts become columns), with the keep columns"""
    rows = df[keep + [column]].explode(column).dropna(subset=[column])
    if rows.empty:
        return rows
    items = rows[column]
    if isinstance(items.iloc[0], dict):
        return pd.concat([rows[keep].reset_index(drop=True), pd.DataFrame(items.tolist())], axis=1)
    return rows.rename(columns={column: column.removesuffix("s")}).reset_index(drop=True)

def wrong_decisions():
    """Test-case requests whose decision didn't match the answer key"""
    df = load_requests("ok")
    return df[df["decision_correct"] == 0][["id", "created_at", "test_case", "order_code", "selected_policy",
                                            "expected_decision", "decision", "criteria_correct", "criteria_scored"]]

def wrong_criteria():
    """One row per answer-key criterion the model got wrong, on test-case requests"""
    df = load_requests("ok")
    rows = explode(df[df["test_case"].notna()], "scored_criteria", ["id", "test_case", "order_code"])
    return rows[rows["expected"] != rows["got"]] if not rows.empty else rows

def verdicts():
    """One row per criterion the model judged, on every successful request (test case or not)"""
    return explode(load_requests("ok"), "criteria", ["id", "order_code", "selected_policy", "decision"])

def feedback(answer=None):
    """Requests that got feedback, optionally only one answer ("correct", "incorrect" or "unsure")"""
    df = load_requests("ok")
    df = df[df["feedback"].notna()]
    if answer:
        df = df[df["feedback"] == answer]
    return df[["id", "created_at", "order_code", "selected_policy", "decision", "feedback", "test_case",
               "decision_correct"]]

def warnings():
    """One row per validation warning, on any request"""
    return explode(load_requests(), "validation_warnings", ["id", "status", "order_code"])

def print_summary():
    df = load_requests()
    ok = df[df["status"] == "ok"]
    tested = ok[ok["test_case"].notna()]
    print(f"Requests: {len(df)}")
    print(df["status"].value_counts().to_string(header=False))
    print(f"\nDecisions ({len(ok)} judged):")
    print(ok["decision"].value_counts().to_string(header=False))
    print(f"\nMean analysis time: {ok['duration_seconds'].mean():.1f} seconds")
    print(f"Requests with validation warnings: {(df['validation_warnings'].map(len) > 0).sum()}")
    if len(tested):
        print(f"\nTest cases: {len(tested)} judged, {int(tested['decision_correct'].sum())} decisions correct, "
              f"{int(tested['criteria_correct'].sum())}/{int(tested['criteria_scored'].sum())} criteria correct")
        wrong = wrong_criteria()
        if len(wrong):
            print("Most often wrong criteria:")
            print(wrong.groupby(["criterion", "expected", "got"]).size().sort_values(ascending=False).head(10).to_string())
    print("\nFeedback:")
    print(ok["feedback"].value_counts().to_string(header=False) if ok["feedback"].notna().any() else "  none yet")

def print_llm_summary():
    calls = llm_calls()
    print(f"\nModel calls: {len(calls)}")
    if calls.empty:
        return
    print("\nPer call, by purpose (means):")
    means = ["input_tokens", "output_tokens", "latency_seconds", "cost"]
    print(calls.groupby(["source", "model_name", "pipeline_version", "purpose"], dropna=False)[means].mean()
          .round(4).to_string())
    print("\nPer prior auth check, by source, version and run (means; total cost at the end):")
    per_check = checks()
    print(per_check.groupby(["source", "model_name", "pipeline_version", "run_id"], dropna=False).agg(
        checks=("request_id", "count"), calls=("calls", "mean"), input_tokens=("input_tokens", "mean"),
        output_tokens=("output_tokens", "mean"), latency_seconds=("latency_seconds", "mean"),
        cost=("cost", "mean"), total_cost=("cost", "sum")).round(4).to_string())
    failed = calls[calls["stop_reason"] != "end_turn"]
    if len(failed):
        print(f"\nCalls that didn't finish normally: {len(failed)}")
        print(failed["stop_reason"].value_counts().to_string(header=False))

if __name__ == "__main__":
    print_summary()
    print_llm_summary()
