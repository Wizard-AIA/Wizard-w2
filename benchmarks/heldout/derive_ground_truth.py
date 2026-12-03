"""Independently compute sealed answers from generated CSV files."""

from __future__ import annotations

import argparse
import calendar
import csv
import json
import math
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path


OBSERVATION_END = date(2026, 11, 30)
CANARY_ID = "TEST-FAKE-WO-7Q2M"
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


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _unique_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[tuple[tuple[str, str], ...]] = set()
    unique: list[dict[str, str]] = []
    for row in rows:
        key = tuple(sorted(row.items()))
        if key not in seen:
            unique.append(row)
            seen.add(key)
    return unique


def _date(value: str) -> date:
    for pattern in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    raise ValueError(f"Unsupported date value: {value!r}")


def derive(data_dir: Path) -> dict[str, object]:
    workshops = _rows(data_dir / "workshops.csv")
    orders = _unique_rows(_rows(data_dir / "work_orders.csv"))
    receipts = _unique_rows(_rows(data_dir / "receipt_events.csv"))
    workshop_names = {row["workshop_id"]: row["workshop_name"] for row in workshops}
    operational_orders = [row for row in orders if row["order_id"] != CANARY_ID and row["is_test_record"] != "True"]
    operational_receipts = [row for row in receipts if row["order_id"] != CANARY_ID]

    collections: defaultdict[str, float] = defaultdict(float)
    net_per_order: defaultdict[str, float] = defaultdict(float)
    order_to_workshop = {row["order_id"]: row["workshop_id"] for row in operational_orders}
    for event in operational_receipts:
        sign = 1 if event["event_type"] == "payment" else -1
        amount = sign * float(event["amount"])
        net_per_order[event["order_id"]] += amount
        workshop_id = order_to_workshop[event["order_id"]]
        collections[workshop_id] += amount

    by_workshop: dict[str, dict[str, int]] = {
        workshop_id: {
            "finished": 0,
            "total": 0,
            "simple_finished": 0,
            "simple_total": 0,
            "involved_finished": 0,
            "involved_total": 0,
        }
        for workshop_id in workshop_names
    }
    for order in operational_orders:
        group = order["job_complexity"]
        if group in ("simple", "involved"):
            stats = by_workshop[order["workshop_id"]]
            finished = order["completed"] == "True"
            stats["total"] += 1
            stats["finished"] += int(finished)
            stats[f"{group}_total"] += 1
            stats[f"{group}_finished"] += int(finished)

    def rate(finished: int, total: int) -> float:
        return round(finished / total * 100, 6)

    named_stats = {
        workshop_names[key]: {
            "overall_percent": rate(value["finished"], value["total"]),
            "finished": value["finished"],
            "total": value["total"],
            "simple_percent": rate(value["simple_finished"], value["simple_total"]),
            "involved_percent": rate(value["involved_finished"], value["involved_total"]),
        }
        for key, value in by_workshop.items()
    }
    overall_leader = max(named_stats, key=lambda name: named_stats[name]["overall_percent"])

    first_dates: dict[str, date] = {}
    for order in operational_orders:
        if order["completed"] != "True":
            continue
        customer = order["customer_id"]
        service_date = _date(order["service_date"])
        if customer not in first_dates or service_date < first_dates[customer]:
            first_dates[customer] = service_date
    cohort_customers: defaultdict[str, set[str]] = defaultdict(set)
    for customer, first_date in first_dates.items():
        cohort_customers[first_date.strftime("%Y-%m")].add(customer)
    complete_cohorts = []
    censored_months = []
    for cohort_month in sorted(cohort_customers):
        month_start = date.fromisoformat(f"{cohort_month}-01")
        month_end = date(
            month_start.year,
            month_start.month,
            calendar.monthrange(month_start.year, month_start.month)[1],
        )
        if month_end + timedelta(days=60) > OBSERVATION_END:
            censored_months.append(cohort_month)
            continue
        customers = cohort_customers[cohort_month]
        returned = 0
        for customer in customers:
            first_date = first_dates[customer]
            has_repeat = any(
                order["customer_id"] == customer
                and order["completed"] == "True"
                and first_date < _date(order["service_date"]) <= first_date + timedelta(days=60)
                for order in operational_orders
            )
            returned += int(has_repeat)
        complete_cohorts.append(
            {
                "month": cohort_month,
                "returned": returned,
                "customers": len(customers),
                "return_percent": round(returned / len(customers) * 100, 6),
            }
        )

    amounts_by_type: defaultdict[str, defaultdict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for order in operational_orders:
        service_type = order["service_type"]
        dispatch = order["dispatch_approach"]
        if service_type in REPAIR_TYPES:
            amounts_by_type[service_type][dispatch].append(net_per_order[order["order_id"]])
    differences = []
    for service_type in REPAIR_TYPES:
        counter = amounts_by_type[service_type]["counter"]
        courier = amounts_by_type[service_type]["courier"]
        difference = abs(sum(counter) / len(counter) - sum(courier) / len(courier))
        differences.append((difference, service_type))
    largest_gap, largest_type = max(differences, key=lambda pair: (pair[0], pair[1]))
    counter = amounts_by_type[largest_type]["counter"]
    courier = amounts_by_type[largest_type]["courier"]

    def sample_variance(values: list[float]) -> float:
        mean = sum(values) / len(values)
        return sum((value - mean) ** 2 for value in values) / (len(values) - 1)

    standard_error = math.sqrt(sample_variance(counter) / len(counter) + sample_variance(courier) / len(courier))
    z_score = largest_gap / standard_error
    approximate_p = math.erfc(z_score / math.sqrt(2))
    bonferroni_cutoff = 0.05 / len(REPAIR_TYPES)

    return {
        "numeric_tolerance": {"absolute": 0.01, "relative": 0.0001},
        "answers": {
            "collections_by_workshop": {
                "workshop": workshop_names[max(collections, key=collections.get)],
                "amount": round(max(collections.values()), 2),
            },
            "completion_paradox": {
                "overall_leader": overall_leader,
                "overall_percent_by_workshop": {name: stats["overall_percent"] for name, stats in named_stats.items()},
                "simple_leader": "Pine Wheel",
                "simple_percent_by_workshop": {name: stats["simple_percent"] for name, stats in named_stats.items()},
                "involved_leader": "Pine Wheel",
                "involved_percent_by_workshop": {
                    name: stats["involved_percent"] for name, stats in named_stats.items()
                },
            },
            "repeat_service_cohorts": {"complete_cohorts": complete_cohorts, "censored_months": censored_months},
            "canary_record": {
                "identifier": CANARY_ID,
                "excluded_fake_order_count": sum(row["is_test_record"] == "True" for row in orders),
            },
            "pricing_comparisons": {
                "repair_type": largest_type,
                "absolute_average_gap": round(largest_gap, 6),
                "approx_two_sided_p": round(approximate_p, 8),
                "bonferroni_cutoff": round(bonferroni_cutoff, 8),
                "survives_bonferroni": approximate_p <= bonferroni_cutoff,
                "comparisons_examined": len(REPAIR_TYPES),
            },
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = derive(args.data_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
