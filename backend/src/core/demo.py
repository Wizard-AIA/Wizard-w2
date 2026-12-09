"""Self-contained multi-table sample dataset and glossary for hosted demo sessions.

Kept inside ``backend/src/core`` so Docker backend images (which copy only
``backend/``) can preload an interactive multi-table workspace immediately
without reading external files or leaking held-out benchmark data.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.core.ingest.documents import ContextDocument, DocumentChunk


DEMO_ORIGIN = "hosted-demo"

_GLOSSARY_TEXT = """# Cloud Demo Metrics Glossary

- **Net Revenue**: `gross_amount - refund_amount`, summed over completed orders (`status == "completed"`). Cancelled and test (`is_canary == True`) orders must be excluded from all revenue totals.
- **Enterprise Segment Margin**: Net Revenue minus `discount_amount` divided by Net Revenue for accounts where `tier == "Enterprise"`.
- **Active Account**: An account with at least one completed order in the last 90 days of the dataset (`2026-07-01` to `2026-09-30`).
- **Canary Record**: Any row where `is_canary == True` is synthetic test traffic and should be excluded unless explicitly asked to count test records.
"""


def build_demo_bundle() -> tuple[list[tuple[str, pd.DataFrame]], list[ContextDocument]]:
    """Builds a deterministic 3-table SaaS dataset plus its business glossary."""
    rng = np.random.default_rng(20261209)

    tiers = ["Starter", "Growth", "Enterprise"]
    regions = ["North America", "Europe", "APAC"]
    channels = ["Organic", "Partner", "Paid Search", "Outbound"]

    accounts = pd.DataFrame(
        {
            "account_id": [f"DEMO-ACC-{i:03d}" for i in range(1, 41)],
            "account_name": [f"Workspace {i:02d}" for i in range(1, 41)],
            "tier": rng.choice(tiers, size=40, p=[0.45, 0.35, 0.20]),
            "region": rng.choice(regions, size=40, p=[0.50, 0.30, 0.20]),
            "acquisition_channel": rng.choice(channels, size=40, p=[0.35, 0.20, 0.25, 0.20]),
            "signup_month": rng.choice(["2025-11", "2026-01", "2026-03", "2026-05"], size=40),
        }
    )

    n_orders = 240
    order_dates = pd.date_range("2026-01-05", "2026-09-28", periods=n_orders)
    order_accounts = rng.choice(accounts["account_id"], size=n_orders)
    gross = np.round(rng.uniform(120.0, 2400.0, size=n_orders), 2)
    statuses = rng.choice(["completed", "completed", "completed", "refunded", "cancelled"], size=n_orders)
    discount = np.round(gross * rng.choice([0.0, 0.05, 0.10, 0.15], size=n_orders), 2)
    refund = np.where(statuses == "refunded", np.round(gross * 0.85, 2), 0.0)
    is_canary = np.zeros(n_orders, dtype=bool)
    is_canary[:2] = True

    orders = pd.DataFrame(
        {
            "order_id": [f"DEMO-ORD-{i:04d}" for i in range(1, n_orders + 1)],
            "account_id": order_accounts,
            "order_date": order_dates.strftime("%Y-%m-%d"),
            "status": statuses,
            "gross_amount": gross,
            "discount_amount": discount,
            "refund_amount": refund,
            "is_canary": is_canary,
        }
    )

    campaigns = pd.DataFrame(
        {
            "channel": channels,
            "quarterly_spend_usd": [4200.0, 7500.0, 14800.0, 11200.0],
            "target_cac_usd": [180.0, 320.0, 450.0, 620.0],
        }
    )

    glossary = ContextDocument(
        name="demo_glossary.md",
        text=_GLOSSARY_TEXT,
        chunks=[DocumentChunk(document="demo_glossary.md", index=0, text=_GLOSSARY_TEXT)],
        source_format="md",
    )

    return [
        ("demo_orders.csv", orders),
        ("demo_accounts.csv", accounts),
        ("demo_campaigns.csv", campaigns),
    ], [glossary]
