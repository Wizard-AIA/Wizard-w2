"""Deterministically grade structured answers against the sealed fixture."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any


GROUND_TRUTH_PATH = Path(__file__).with_name("ground_truth.json")


def _compare(expected: Any, actual: Any, path: str, absolute: float, relative: float) -> list[str]:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return [f"{path}: expected an object"]
        issues = [f"{path}: missing field" for key in expected.keys() - actual.keys()]
        issues.extend(f"{path}.{key}: unexpected field" for key in actual.keys() - expected.keys())
        for key in expected.keys() & actual.keys():
            issues.extend(_compare(expected[key], actual[key], f"{path}.{key}", absolute, relative))
        return issues
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return [f"{path}: expected a list"]
        if len(expected) != len(actual):
            return [f"{path}: expected {len(expected)} items, received {len(actual)}"]
        return [
            issue
            for index, (expected_item, actual_item) in enumerate(zip(expected, actual, strict=True))
            for issue in _compare(expected_item, actual_item, f"{path}[{index}]", absolute, relative)
        ]
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        if isinstance(actual, bool) or not isinstance(actual, (int, float)) or not math.isfinite(actual):
            return [f"{path}: expected a finite number"]
        tolerance = max(absolute, relative * abs(expected))
        if abs(expected - actual) > tolerance:
            return [f"{path}: expected {expected}, received {actual} (tolerance {tolerance})"]
        return []
    if isinstance(expected, str):
        if not isinstance(actual, str) or actual.strip().casefold() != expected.casefold():
            return [f"{path}: expected {expected!r}, received {actual!r}"]
        return []
    if expected != actual:
        return [f"{path}: expected {expected!r}, received {actual!r}"]
    return []


def grade_answers(answers: dict[str, Any], ground_truth: dict[str, Any]) -> dict[str, Any]:
    """Grade all supplied answers, requiring exactly the registered questions."""
    expected = ground_truth["answers"]
    tolerance = ground_truth["numeric_tolerance"]
    absolute = float(tolerance["absolute"])
    relative = float(tolerance["relative"])
    question_ids = set(expected)
    results: dict[str, dict[str, Any]] = {}
    for question_id in sorted(question_ids | set(answers)):
        if question_id not in expected:
            results[question_id] = {"passed": False, "issues": ["Unknown question identifier."]}
        elif question_id not in answers:
            results[question_id] = {"passed": False, "issues": ["Answer is missing."]}
        else:
            issues = _compare(expected[question_id], answers[question_id], question_id, absolute, relative)
            results[question_id] = {"passed": not issues, "issues": issues}
    passed_count = sum(result["passed"] for result in results.values())
    return {
        "passed": len(results) == len(expected) and passed_count == len(expected),
        "score": f"{passed_count}/{len(expected)}",
        "questions": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--answers", type=Path, required=True)
    parser.add_argument("--ground-truth", type=Path, default=GROUND_TRUTH_PATH)
    args = parser.parse_args()
    answers = json.loads(args.answers.read_text(encoding="utf-8"))
    ground_truth = json.loads(args.ground_truth.read_text(encoding="utf-8"))
    print(json.dumps(grade_answers(answers, ground_truth), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
