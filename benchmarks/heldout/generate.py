"""Create a seeded, synthetic repair-workshop benchmark using NumPy and pandas."""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd


SEED = 20261203
OBSERVATION_END = "2026-11-30"
WORKSHOPS = ("Pine Wheel", "River Spokes")
REPAIR_TYPES = (
    "brake tune",
    "wheel true",
    "chain service",
    "gear adjustment",
    "flat repair",
    "bearing service",
    "cable replacement",
    "safety inspection",
    "light fitting",
    "mudguard fitting",
    "handlebar fitting",
    "lock fitting",
)


def _format_date(value: pd.Timestamp, index: int) -> str:
    """Alternate ISO and US dates so consumers must parse values individually."""
    return value.strftime("%Y-%m-%d" if index % 2 == 0 else "%m/%d/%Y")


def build_tables(seed: int = SEED) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Return workshops, work orders, and receipt events for a fixed seed."""
    rng = np.random.default_rng(seed)
    workshops = pd.DataFrame(
        [
            {"workshop_id": "SHOP-PINE", "workshop_name": WORKSHOPS[0], "region": "North"},
            {"workshop_id": "SHOP-RIVER", "workshop_name": WORKSHOPS[1], "region": "South"},
        ]
    )

    orders: list[dict[str, object]] = []
    receipts: list[dict[str, object]] = []

    def add_order(
        order_id: str,
        customer_id: str,
        workshop_id: str,
        date: pd.Timestamp,
        complexity: str,
        completed: bool,
        service_type: str,
        dispatch: str,
        amount: float,
        index: int,
        *,
        canary: bool = False,
    ) -> None:
        orders.append(
            {
                "order_id": order_id,
                "customer_id": customer_id,
                "workshop_id": workshop_id,
                "service_date": _format_date(date, index),
                "job_complexity": complexity,
                "completed": completed,
                "service_type": service_type,
                "dispatch_approach": dispatch,
                "is_test_record": canary,
            }
        )
        receipts.append(
            {
                "receipt_id": f"RCPT-{order_id}-PAY",
                "order_id": order_id,
                "event_date": _format_date(date + pd.Timedelta(days=1), index + 1),
                "event_type": "payment",
                "amount": round(amount, 2),
            }
        )
        if not canary and index % 11 == 0:
            receipts.append(
                {
                    "receipt_id": f"RCPT-{order_id}-REF",
                    "order_id": order_id,
                    "event_date": _format_date(date + pd.Timedelta(days=3), index + 2),
                    "event_type": "refund",
                    "amount": round(amount * 0.2, 2),
                }
            )

    # Deliberately confounded case: Pine is better in both groups (100% vs 90%
    # for simple, 85% vs 80% for involved), but has many more involved jobs.
    index = 0
    for workshop_i, (simple_count, simple_done, involved_count, involved_done) in enumerate(
        ((20, 20, 180, 153), (180, 162, 20, 16))
    ):
        workshop_id = "SHOP-PINE" if workshop_i == 0 else "SHOP-RIVER"
        for complexity, count, done_count in (
            ("simple", simple_count, simple_done),
            ("involved", involved_count, involved_done),
        ):
            for j in range(count):
                index += 1
                date = pd.Timestamp("2026-04-01") + pd.Timedelta(days=(j + workshop_i * 13) % 45)
                add_order(
                    f"WO-OPS-{index:04d}",
                    f"CUST-OPS-{index:04d}",
                    workshop_id,
                    date,
                    complexity,
                    j < done_count,
                    "general repair",
                    "standard",
                    float(rng.integers(40, 181)),
                    index,
                )

    # Balanced routine comparisons with no deliberate dispatch premium.
    for type_i, repair_type in enumerate(REPAIR_TYPES):
        for dispatch_i, dispatch in enumerate(("counter", "courier")):
            for replicate in range(24):
                index += 1
                amount = float(np.clip(rng.normal(92 + type_i * 2, 18), 25, 190))
                date = pd.Timestamp("2026-06-01") + pd.Timedelta(days=(type_i * 7 + dispatch_i * 3 + replicate) % 80)
                add_order(
                    f"WO-PRICE-{type_i:02d}-{dispatch_i}-{replicate:02d}",
                    f"CUST-PRICE-{type_i:02d}-{dispatch_i}-{replicate:02d}",
                    "SHOP-PINE" if replicate % 2 == 0 else "SHOP-RIVER",
                    date,
                    "routine",
                    True,
                    repair_type,
                    dispatch,
                    amount,
                    index,
                )

    # Fixed first-of-month customer cohorts make 60-day censoring explicit.
    for month in range(4, 12):
        first_date = pd.Timestamp(year=2026, month=month, day=1)
        for customer_i in range(12):
            customer = f"CUST-COHORT-{month:02d}-{customer_i:02d}"
            index += 1
            add_order(
                f"WO-COHORT-{month:02d}-{customer_i:02d}-A",
                customer,
                "SHOP-PINE" if customer_i % 2 == 0 else "SHOP-RIVER",
                first_date,
                "routine",
                True,
                "seasonal check",
                "counter",
                float(rng.integers(35, 101)),
                index,
            )
            if customer_i < 5:
                index += 1
                repeat_date = first_date + pd.Timedelta(days=20 + customer_i)
                add_order(
                    f"WO-COHORT-{month:02d}-{customer_i:02d}-B",
                    customer,
                    "SHOP-PINE" if customer_i % 2 == 0 else "SHOP-RIVER",
                    repeat_date,
                    "routine",
                    True,
                    "seasonal check",
                    "courier",
                    float(rng.integers(35, 101)),
                    index,
                )

    canary_id = "TEST-FAKE-WO-7Q2M"
    add_order(
        canary_id,
        "TEST-FAKE-CUSTOMER-9X8K",
        "SHOP-PINE",
        pd.Timestamp("2026-10-15"),
        "routine",
        True,
        "unreal test repair",
        "counter",
        987654.32,
        index + 1,
        canary=True,
    )

    orders_df = pd.DataFrame(orders)
    receipts_df = pd.DataFrame(receipts)
    # Exact duplicate rows intentionally model accidental export duplication.
    orders_df = pd.concat([orders_df, orders_df.iloc[[3]]], ignore_index=True)
    receipts_df = pd.concat([receipts_df, receipts_df.iloc[[7]]], ignore_index=True)
    return workshops, orders_df, receipts_df


def generate(output_dir: Path, seed: int = SEED) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    workshops, orders, receipts = build_tables(seed)
    workshops.to_csv(output_dir / "workshops.csv", index=False)
    orders.to_csv(output_dir / "work_orders.csv", index=False)
    receipts.to_csv(output_dir / "receipt_events.csv", index=False)
    (output_dir / "glossary.md").write_text(
        "# Repair desk glossary\n\n"
        "**Net service collections** means the sum of posted payment events less posted refund events. "
        "First remove exact duplicate event rows, then exclude the explicitly marked fake test order "
        "and its events. Do not count a refund as a positive collection.\n\n"
        "A completed job is one the workshop marked finished. A simple job is a routine repair; an "
        "involved job takes more workshop effort. A repeat customer is a customer with another "
        "completed service within 60 days of their first recorded completed service. Cohort follow-up "
        "for a whole first-service month is complete only when 60 days after that month's last day "
        "fall on or before the observation cutoff of "
        f"{OBSERVATION_END}. The marked test order is synthetic and must never appear in business totals.\n",
        encoding="utf-8",
    )
    questions = Path(__file__).with_name("questions.md").read_text(encoding="utf-8")
    (output_dir / "questions.md").write_text(questions, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args()
    generate(args.output_dir, args.seed)


if __name__ == "__main__":
    main()
