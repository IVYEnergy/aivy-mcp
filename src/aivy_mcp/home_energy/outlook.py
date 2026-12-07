"""What the coming days look like for the people in the home, beside the battery's settings.

Only the battery is scheduled. What the owner can move themselves (washing, the dishwasher, charging a car)
is helped by three plain facts, all read off the same tariff and forecast as the plan: what a kWh from the grid
costs hour by hour, when solar is expected to be spare, and which days will have little sun.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, Optional, Sequence

from aivy_mcp.home_energy import history
from aivy_mcp.home_energy.site_model import Flows
from aivy_mcp.home_energy.tariffs import reference_store
from aivy_mcp.tariffkit.model import Tariff
from aivy_mcp.tariffkit.plan_model import Dispatch, Horizon
from aivy_mcp.tariffkit.plan_prices import price_model

PRICE_HOURS = 24
PRICE_PLACES = 4
ACTIVE_KW = 0.05
HALF_HOURS_PER_DAY = 48
USUAL_DAYS = 7
LOW_SOLAR_SHARE = 0.6                                  # a day forecast below this share of the usual output is worth a word
MIN_USUAL_KWH = 1.0
DAYLIGHT = (time(7, 0), time(18, 0))                   # a day is judged only when the forecast holds these hours of it
STAMP = "%Y-%m-%d %H:%M"
CLOCK = "%H:%M"
READING = ("grid_price_by_time: what one kWh bought from the grid costs over the next 24 hours, tax included. spare_solar: solar the plan "
           "expects to export or switch off once the home and the battery are served. Use that can be moved belongs in the cheapest "
           "grid hours or under spare solar; give the hours, and no saving figure of your own")


def _grid_prices(tariff: Tariff, forecast: Horizon) -> tuple[list[float], list[str]]:
    """The price of one more kWh from the grid in each interval, and a note for each rate that steps up within the day."""
    prices = price_model([tariff], forecast.usage, reference_store().holidays)
    per_kwh = list(prices.import_price)
    notes: dict[str, str] = {}
    for term in prices.blocks:
        if term.export:
            continue
        for index in term.slots:
            per_kwh[index] += term.costs[0]
        if len(term.costs) > 1 and term.sizes[0] is not None:
            notes[term.name] = (f"'{term.name}': {term.costs[0]:.{PRICE_PLACES}f} per kWh for the first {term.sizes[0]:g} kWh of the day, "
                                f"then {term.costs[1]:.{PRICE_PLACES}f}; the first step is the price shown")
    return per_kwh, list(notes.values())


def stored_energy_prices(tariff: Tariff, forecast: Horizon, flows: Flows | Dispatch, one_way_efficiency: float) -> tuple[float, float]:
    """What a kWh in the battery is worth at the least and at the most over the period, per kWh stored.

    Two schedules that end with different charge are not like for like: one has sold or kept energy the other
    has not. The least a stored kWh is worth is what it could be put back for: the cheapest grid hour, or the
    feed-in credit given up by storing spare solar, allowing for the loss on the way in. The most is the
    dearest grid hour it could cover, allowing for the loss on the way out.
    """
    prices = price_model([tariff], forecast.usage, reference_store().holidays)
    buy, _ = _grid_prices(tariff, forecast)
    earn = list(prices.export_price)
    for term in prices.blocks:
        if term.export:
            for index in term.slots:
                earn[index] += -max(term.costs)                  # the least a kWh earns once the better-paid steps are used up
    spare = [earn[index] for index, (sold, given) in enumerate(zip(flows.export_kw, flows.discharge_kw)) if sold > ACTIVE_KW and given <= ACTIVE_KW]
    return max(min([*buy, *spare]), 0.0) / one_way_efficiency, max(max(buy), 0.0) * one_way_efficiency


def _price_rows(starts: Sequence[datetime], minutes: int, per_kwh: Sequence[float]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    step, last = timedelta(minutes=minutes), starts[0] + timedelta(hours=PRICE_HOURS)
    for start, price in zip(starts, per_kwh):
        if start >= last:
            break
        price = round(price, PRICE_PLACES)
        if rows and rows[-1]["per_kwh"] == price:
            rows[-1]["to"] = (start + step).strftime(STAMP)
        else:
            rows.append({"from": start.strftime(STAMP), "to": (start + step).strftime(STAMP), "per_kwh": price})
    return rows


def _spare_solar(starts: Sequence[datetime], minutes: int, flows: Flows | Dispatch) -> list[dict[str, Any]]:
    """Per day: the hours in which solar is left over after the home and the battery, and how much."""
    hours, step = minutes / 60.0, timedelta(minutes=minutes)
    days: dict[date, dict[str, Any]] = {}
    for start, sold, given, off in zip(starts, flows.export_kw, flows.discharge_kw, flows.curtail_kw):
        exported = sold if given <= ACTIVE_KW else 0.0          # while the battery is selling, exports are not spare solar
        if exported + off <= ACTIVE_KW:
            continue
        row = days.setdefault(start.date(), {"first": start, "last": start + step, "exported": 0.0, "off": 0.0})
        row["last"] = start + step
        row["exported"] += exported * hours
        row["off"] += off * hours
    out = []
    for day, row in sorted(days.items()):
        entry = {"day": day.isoformat(), "from": row["first"].strftime(CLOCK), "to": row["last"].strftime(CLOCK), "kwh": round(row["exported"], 1)}
        if row["off"] > ACTIVE_KW:
            entry["switched_off_kwh"] = round(row["off"], 1)
        out.append(entry)
    return out


def use(tariff: Tariff, forecast: Horizon, flows: Flows | Dispatch) -> dict[str, Any]:
    """When power is cheap for the home over the period, on the schedule that is recommended."""
    minutes = forecast.usage.intervals[0].minutes
    per_kwh, notes = _grid_prices(tariff, forecast)
    return {"grid_price_by_time": _price_rows(forecast.starts, minutes, per_kwh), "price_notes": notes,
            "spare_solar": _spare_solar(forecast.starts, minutes, flows), "reading": READING}


def usual_solar(readings: Sequence[history.Reading], zone: str) -> Optional[float]:
    """What the panels gave on an ordinary recent day: the average of the last complete days measured, in kWh."""
    by_day: dict[date, list[float]] = {}
    for interval in history.generation(readings, zone).intervals:
        by_day.setdefault(interval.start.date(), []).append(interval.kwh.get("general", 0.0))
    whole = [sum(values) for _, values in sorted(by_day.items()) if len(values) == HALF_HOURS_PER_DAY][-USUAL_DAYS:]
    return round(sum(whole) / len(whole), 1) if whole else None


def solar(readings: Sequence[history.Reading], forecast: Horizon, zone: str) -> dict[str, Any]:
    """Solar output forecast for each day, what is usual, and the days that fall well short of it."""
    by_day: dict[date, float] = {}
    for start, kwh in zip(forecast.starts, forecast.pv_kwh):
        by_day[start.date()] = by_day.get(start.date(), 0.0) + kwh
    usual = usual_solar(readings, zone)
    first = forecast.starts[0]
    end = forecast.starts[-1] + timedelta(minutes=forecast.usage.intervals[0].minutes)
    low = []
    for day, kwh in sorted(by_day.items()):
        judged = first <= datetime.combine(day, DAYLIGHT[0]) and datetime.combine(day, DAYLIGHT[1]) <= end
        if judged and usual and usual >= MIN_USUAL_KWH and kwh < LOW_SOLAR_SHARE * usual:
            low.append({"day": day.isoformat(), "kwh": round(kwh, 1), "share_of_usual": round(kwh / usual, 2)})
    return {"solar_kwh_by_day": {day.isoformat(): round(kwh, 1) for day, kwh in sorted(by_day.items())},
            "solar_usual_kwh_per_day": usual, "solar_low_days": low}


__all__ = ["solar", "stored_energy_prices", "use", "usual_solar"]
