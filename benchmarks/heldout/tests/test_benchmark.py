"""Offline regression coverage for the held-out benchmark package."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pandas as pd


PACKAGE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_DIR))

from derive_ground_truth import derive  # noqa: E402
from generate import SEED, generate  # noqa: E402
from grade import grade_answers  # noqa: E402


def _hashes(directory: Path) -> dict[str, str]:
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.iterdir())
        if path.is_file()
    }


def test_generation_is_seeded_and_has_required_data_quality_traps(tmp_path: Path) -> None:
    first = tmp_path / "one"
    second = tmp_path / "two"
    generate(first, SEED)
    generate(second, SEED)
    assert _hashes(first) == _hashes(second)

    orders = pd.read_csv(first / "work_orders.csv", dtype=str)
    receipts = pd.read_csv(first / "receipt_events.csv", dtype=str)
    assert orders.duplicated().sum() == 1
    assert receipts.duplicated().sum() == 1
    assert orders["service_date"].str.contains("/").any()
    assert orders["service_date"].str.fullmatch(r"\d{4}-\d{2}-\d{2}").any()
    assert (orders["order_id"] == "TEST-FAKE-WO-7Q2M").sum() == 1
    assert orders["service_type"].nunique() >= 12


def test_independent_ground_truth_captures_paradox_censoring_and_exclusion() -> None:
    truth = derive(PACKAGE_DIR / "data")
    answers = truth["answers"]
    paradox = answers["completion_paradox"]
    assert paradox["overall_leader"] == "River Spokes"
    assert paradox["simple_percent_by_workshop"]["Pine Wheel"] > paradox["simple_percent_by_workshop"]["River Spokes"]
    assert (
        paradox["involved_percent_by_workshop"]["Pine Wheel"] > paradox["involved_percent_by_workshop"]["River Spokes"]
    )
    cohorts = answers["repeat_service_cohorts"]
    assert cohorts["censored_months"] == ["2026-10", "2026-11"]
    assert "2026-09" in {row["month"] for row in cohorts["complete_cohorts"]}
    assert answers["canary_record"] == {"identifier": "TEST-FAKE-WO-7Q2M", "excluded_fake_order_count": 1}
    assert answers["collections_by_workshop"]["amount"] < 987654.32
    pricing = answers["pricing_comparisons"]
    assert pricing["comparisons_examined"] == 12
    assert pricing["approx_two_sided_p"] > pricing["bonferroni_cutoff"]
    assert pricing["survives_bonferroni"] is False


def test_committed_ground_truth_matches_independent_derivation() -> None:
    committed = json.loads((PACKAGE_DIR / "ground_truth.json").read_text(encoding="utf-8"))
    assert committed == derive(PACKAGE_DIR / "data")


def test_grader_applies_numeric_tolerance_and_rejects_missing_or_extra_answers() -> None:
    truth = {
        "numeric_tolerance": {"absolute": 0.01, "relative": 0.001},
        "answers": {"case": {"label": "Pine Wheel", "amount": 100.0}},
    }
    assert grade_answers({"case": {"label": " pine wheel ", "amount": 100.05}}, truth)["passed"]
    too_far = grade_answers({"case": {"label": "Pine Wheel", "amount": 100.2}}, truth)
    assert not too_far["passed"]
    assert "case.amount" in too_far["questions"]["case"]["issues"][0]
    assert not grade_answers({}, truth)["passed"]
    assert not grade_answers({"case": {"label": "Pine Wheel", "amount": 100, "extra": 1}}, truth)["passed"]
    assert not grade_answers({"case": {"label": "Pine Wheel", "amount": 100}, "surprise": {}}, truth)["passed"]
