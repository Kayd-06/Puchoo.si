"""Build synthetic SQL examples with schema-disjoint validation and test sets."""

import argparse
from collections import Counter
import json
from pathlib import Path
from random import Random
import sqlite3

from apps.core.guardrails import SQLGuardrailError, SQLGuardrails, SchemaCatalog
from apps.core.llm_client import LocalMLXSQLClient, SQLGenerationError, _extract_sql, local_semantic_feedback
from apps.core.semantic_layer import build_query_plan, render_planned_question
from apps.core.spreadsheet_grounding import spreadsheet_feedback


# Each split uses different schemas, values and names. No workspace data is read.
DATASETS = {
    "train": [
        ("orders", "region", "sales", "Delhi", "Mumbai"),
        ("shipments", "carrier", "shipping_cost", "Atlas", "Swift"),
        ("claims", "department", "refund_amount", "Home", "Office"),
        ("donations", "program", "donation_amount", "Food", "Housing"),
        ("inventory", "product", "units", "Pen", "Book"),
        ("sessions", "topic", "minutes", "Maths", "History"),
    ],
    "valid": [("expenses", "category", "expense_amount", "Travel", "Supplies")],
    "test": [
        ("attendance", "grade", "minutes_present", "Grade 8", "Grade 9"),
        ("payouts", "vendor", "paid_amount", "Cedar", "Palm"),
    ],
}


class CapturePrompt(LocalMLXSQLClient):
    def __init__(self, sql):
        self.sql = sql

    def _chat(self, *, system, user, max_tokens=None):
        self.messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
            {"role": "assistant", "content": self.sql},
        ]
        return self.sql


def pairs(table, group, metric, selected):
    label = metric.replace("_", " ")
    yield f"How many rows are in {table}?", f"SELECT COUNT(*) AS record_count FROM {table}"
    yield f"Show the average {label}.", f"SELECT AVG({metric}) AS average_value FROM {table}"
    yield f"Show total {label} by {group}.", (
        f"SELECT {group}, SUM({metric}) AS total_value FROM {table} GROUP BY {group}"
    )
    yield f"How many distinct values of {group} are recorded?", (
        f"SELECT COUNT(DISTINCT {group}) AS distinct_count FROM {table}"
    )
    yield f"What is the highest recorded {label}?", f"SELECT MAX({metric}) AS maximum_value FROM {table}"
    yield f"Find the total {label} for '{selected}'.", (
        f"SELECT SUM({metric}) AS total_value FROM {table} WHERE {group} = '{selected}'"
    )
    yield f"Count the rows with {label} above 30.", (
        f"SELECT COUNT(*) AS record_count FROM {table} WHERE {metric} > 30"
    )
    yield f"Show the minimum and maximum {label}.", (
        f"SELECT MIN({metric}) AS minimum_value, MAX({metric}) AS maximum_value FROM {table}"
    )
    yield f"Total {label} recorded in March 2026", (
        f"SELECT SUM({metric}) AS total_value FROM {table} "
        "WHERE recorded_on >= '2026-03-01' AND recorded_on < '2026-04-01'"
    )
    yield f"Which {group} had the highest total {label}?", (
        f"SELECT {group}, SUM({metric}) AS total_value FROM {table} "
        f"GROUP BY {group} ORDER BY total_value DESC, {group} ASC LIMIT 1"
    )


def synthetic_cases(split):
    for table, group, metric, selected, other in DATASETS[split]:
        schema = f"Table: {table}\nColumns: {group} (TEXT), {metric} (INTEGER), recorded_on (TEXT)"
        amounts = Random(table).sample(range(5, 100), 3)
        with sqlite3.connect(":memory:") as db:
            db.execute(f"CREATE TABLE {table} ({group} TEXT, {metric} INTEGER, recorded_on TEXT)")
            db.executemany(
                f"INSERT INTO {table} VALUES (?, ?, ?)",
                [(selected, amounts[0], "2026-03-01"), (selected, amounts[1], "2026-04-01"),
                 (other, amounts[2], "2026-03-31"), (other, None, "2026-02-28")],
            )
            db.execute("PRAGMA query_only = ON")
            guard = SQLGuardrails(catalog=SchemaCatalog.from_mapping({table: [group, metric, "recorded_on"]}))
            for question, sql in pairs(table, group, metric, selected):
                planned_question = render_planned_question(build_query_plan(schema, question))
                yield db, guard, schema, question, planned_question, sql


def build_dataset(output: Path):
    output.mkdir(parents=True, exist_ok=True)
    for split in DATASETS:
        records = []
        for db, guard, schema, question, planned_question, sql in synthetic_cases(split):
            approved = guard.validate_and_clamp(sql).sql
            assert not spreadsheet_feedback(question, approved, "sqlite", schema=schema)
            assert db.execute(approved).fetchall()
            provider = CapturePrompt(sql)
            provider.generate_sql(schema=schema, question=planned_question)
            records.append(json.dumps({"messages": provider.messages}, ensure_ascii=False))
        (output / f"{split}.jsonl").write_text("\n".join(records) + "\n", encoding="utf-8")
        print(f"{split}: {len(records)} examples")


def evaluate(model_name, adapter, selected_cases):
    from mlx_lm import batch_generate, load

    model, tokenizer = load(model_name, adapter_path=str(adapter) if adapter else None)
    prompts = {}
    for index, (_, _, schema, _, planned_question, gold) in enumerate(synthetic_cases("test"), start=1):
        if selected_cases and index not in selected_cases:
            continue
        provider = CapturePrompt(gold)
        provider.generate_sql(schema=schema, question=planned_question)
        prompts[index] = tokenizer.apply_chat_template(provider.messages[:2], add_generation_prompt=True)

    if not prompts:
        raise ValueError("No held-out prompts match the requested case numbers.")
    completions = {}
    indices = list(prompts)
    for start in range(0, len(indices), 4):
        batch = indices[start:start + 4]
        generated = batch_generate(model, tokenizer, [prompts[index] for index in batch], max_tokens=120)
        completions.update(zip(batch, generated.texts, strict=True))
        print(f"Generated {len(completions)}/{len(prompts)} held-out proposals", flush=True)

    counts = Counter()
    for index, (db, guard, schema, question, _, gold) in enumerate(synthetic_cases("test"), start=1):
        if index not in completions:
            continue
        try:
            candidate = _extract_sql(completions[index])
            approved = guard.validate_and_clamp(candidate).sql
            issues = spreadsheet_feedback(question, approved, "sqlite", schema=schema)
            issues.extend(local_semantic_feedback(question, approved, schema))
            if issues:
                outcome = "blocked"
            else:
                rows = Counter(db.execute(approved).fetchall())
                expected = Counter(db.execute(gold).fetchall())
                outcome = "correct" if rows == expected else "incorrect"
        except (SQLGuardrailError, SQLGenerationError, sqlite3.DatabaseError):
            outcome = "blocked"
        counts[outcome] += 1
        print(f"Case {index}: {outcome}", flush=True)
    print(json.dumps(counts, sort_keys=True), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--model", help="Evaluate this MLX model on the held-out data")
    parser.add_argument("--adapter", type=Path, help="Use this LoRA adapter during evaluation")
    parser.add_argument("--cases", type=int, nargs="+", help="Evaluate only these one-based test case numbers")
    args = parser.parse_args()
    if args.model:
        evaluate(args.model, args.adapter, args.cases)
    else:
        build_dataset(args.output)
