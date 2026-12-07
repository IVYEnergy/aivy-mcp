"""Sample data shared by the home energy tests: one household tariff and a stand-in for the history endpoint."""
from __future__ import annotations

from datetime import datetime, timedelta

ZONE = "Australia/Adelaide"

HOME_TARIFF = {
    "id": "home.test.tou", "market": "AU", "jurisdiction": "SA", "distributor": "sapn", "kind": "retail_plan",
    "customer_class": "residential", "name": "Test TOU", "provider": "Test Retail", "valid_from": "2026-07-01",
    "timezone": ZONE, "currency": "AUD", "holidays": "AU-SA", "tax": {"name": "GST", "rate": 0.1, "included": False},
    "source": {"title": "the customer's bill", "publisher": "Test Retail", "retrieved": "2026-11-23"},
    "charges": [
        {"kind": "fixed", "name": "Supply charge", "rate": 1.5, "per": "day"},
        {"kind": "energy", "name": "Peak", "period": "peak", "register": "general",
         "when": [{"days": "all", "times": [["15:00", "21:00"]]}], "rate": 0.50},
        {"kind": "energy", "name": "Free", "period": "shoulder", "register": "general",
         "when": [{"days": "all", "times": [["11:00", "14:00"]]}], "rate": 0.0},
        {"kind": "energy", "name": "Other", "period": "offpeak", "register": "general", "otherwise": True, "rate": 0.30},
        {"kind": "energy", "name": "Feed-in evening", "register": "export", "group": "feed_in", "period": "feedin_peak",
         "when": [{"days": "all", "times": [["18:00", "21:00"]]}], "rate": 0.15, "credit": True, "taxable": False},
        {"kind": "energy", "name": "Feed-in other", "register": "export", "group": "feed_in", "period": "feedin_other",
         "otherwise": True, "rate": 0.05, "credit": True, "taxable": False},
    ],
}


def curve(day: str, rows: int = 288, **series) -> dict:
    """A /curve reply for one local day: flat values unless a series is given."""
    start = datetime.fromisoformat(f"{day}T00:00:00+10:30")
    flat = {"pv": 0.0, "load": 600.0, "battery": 0.0, "soc": 50.0, "grid_import": 600.0, "grid_export": 0.0}
    return {"id": "sungrow:1", "timezone": ZONE, "granularity_seconds": 300,
            "local_times": [(start + timedelta(minutes=5 * i)).isoformat() for i in range(rows)],
            "series": {name: list(series.get(name, [value] * rows)) for name, value in flat.items()}}
