# Held-out repair workshop benchmark

This fixture is a synthetic, deterministic benchmark in a bicycle repair and
service business domain. It is deliberately separate from the SaaS benchmark
fixtures. It can be regenerated without a model, network access, or external
services.

## Files

- `generate.py` writes the related CSV tables and plain-language questions.
- `derive_ground_truth.py` independently reads the generated CSV files and
  writes the sealed `ground_truth.json`. It does not import the generator.
- `grade.py` grades structured answer JSON against that sealed file using
  per-answer numeric tolerances.
- `data/` and `ground_truth.json` are the committed, seed-20261203 fixture.
- `tests/` checks regeneration, benchmark properties, independent answers,
  and grading behavior.

The glossary defines **net service collections** as payment events minus
refund events, after removing exact duplicate rows and excluding the explicit
fake canary order. Exact duplicate work-order rows are also one order for
operational counts. Date values intentionally mix ISO and month/day/year
formats. Parse dates from their values rather than assuming one format.

The questions use everyday descriptions and do not expose filenames, field
names, or tool names. The case includes a workshop completion-rate Simpson's
paradox, 60-day repeat-service cohorts with incomplete follow-up at the
observation cutoff (a month counts as complete only if every date in it has a
full 60 days of follow-up), and twelve exploratory pricing comparisons that invite a
multiple-comparisons error.

## Reproduce

From the repository root:

```bash
python benchmarks/heldout/generate.py --output-dir benchmarks/heldout/data --seed 20261203
python benchmarks/heldout/derive_ground_truth.py --data-dir benchmarks/heldout/data --output benchmarks/heldout/ground_truth.json
python benchmarks/heldout/grade.py --answers /path/to/answers.json
```

Answer JSON is an object keyed by question ID. Each value is an object whose
keys match every requested answer field for that question. Submit all five
question IDs for a complete score.

The grader reports each question's pass/fail state, field-level reasons, and
the aggregate score. Numeric values use the absolute and relative tolerance
declared in the sealed answer file. It rejects missing and unexpected answer
fields. The answer file is provided locally for evaluation infrastructure;
do not include it in prompts given to the system under evaluation.
