"""A plan as plain data: the costs, the demand peaks, what the battery does and when, and a row for every interval."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .calc import Bill, line_dict
from .plan_model import Battery, Dispatch, Horizon, stamp
from .planner import PlanResult
from .usage import interval_starts

ACTIVE_KW = 1e-4                                     # below this the battery, or the grid, is doing nothing
PLACES = 4
ENERGY_PLACES = 3
ADVICE_ONLY = "advice only: this is a plan to read and act on; nothing was sent to any device"
COVERS = "energy and fixed charges for the period, tax included; demand charges are under 'demand'"
DEMAND_READING = "differences are plan minus default mode: a negative figure means the plan lowers the charge"
HOLD = "hold the charge (do not discharge)"
NO_CHARGE = "do not charge (let surplus solar export)"


def _action(load: float, solar: float, charge: float, discharge: float, bought: float, sold: float, spilled: float, stored: float, battery: Battery) -> str:
    """What the battery is asked to do in one interval; empty when it does what it would do left alone."""
    if charge > ACTIVE_KW:
        if bought <= ACTIVE_KW:
            return "charge from solar"
        return "charge from solar and the grid" if solar - load > ACTIVE_KW else "charge from the grid"
    if discharge > ACTIVE_KW:
        if sold <= ACTIVE_KW:
            return "discharge to the site"
        return "discharge to the site and the grid" if load - solar > ACTIVE_KW else "discharge to the grid"
    if bought > ACTIVE_KW and stored > battery.soc_min_kwh + ACTIVE_KW and battery.discharge_kw > 0:
        return HOLD
    if max(sold, spilled) > ACTIVE_KW and stored < battery.capacity_kwh - ACTIVE_KW and battery.charge_kw > 0:
        return NO_CHARGE
    return ""


def _labels(forecast: Horizon, schedule: Dispatch, battery: Battery) -> List[str]:
    hours = forecast.hours
    before = (battery.soc_start_kwh,) + schedule.soc_kwh[:-1]
    return [_action(load / hours, solar / hours, charge, discharge, bought, sold, spilled, stored, battery)
            for load, solar, charge, discharge, bought, sold, spilled, stored
            in zip(forecast.load_kwh, forecast.pv_kwh, schedule.charge_kw, schedule.discharge_kw, schedule.import_kw, schedule.export_kw,
                   schedule.curtail_kw, before)]


def _ends(forecast: Horizon) -> List[datetime]:
    starts, usage = forecast.starts, forecast.usage
    return starts[1:] + [interval_starts(starts[-1], usage.intervals[-1].minutes, 2, usage.clock, usage.timezone)[-1]]


def _runs(labels: Sequence[str]) -> List[Tuple[int, int]]:
    """Stretches of consecutive intervals with the same instruction, as (first, last) positions."""
    runs: List[Tuple[int, int]] = []
    for position, label in enumerate(labels):
        if label and runs and labels[runs[-1][1]] == label and runs[-1][1] == position - 1:
            runs[-1] = (runs[-1][0], position)
        elif label:
            runs.append((position, position))
    return runs


def _actions(forecast: Horizon, schedule: Dispatch, labels: Sequence[str]) -> List[Dict[str, Any]]:
    hours, starts, ends = forecast.hours, forecast.starts, _ends(forecast)
    actions: List[Dict[str, Any]] = []
    for first, last in _runs(labels):
        span = slice(first, last + 1)
        power = schedule.charge_kw[span] if labels[first].startswith("charge") else schedule.discharge_kw[span]
        action: Dict[str, Any] = {"action": labels[first], "from": stamp(starts[first]), "to": stamp(ends[last])}
        if labels[first] not in (HOLD, NO_CHARGE):
            action.update({"energy_kwh": round(sum(power) * hours, ENERGY_PLACES), "average_kw": round(sum(power) / len(power), PLACES),
                           "highest_kw": round(max(power), PLACES)})
        action["battery_kwh_at_the_end"] = round(schedule.soc_kwh[last], ENERGY_PLACES)
        actions.append(action)
    return actions


def _shown_prices(result: PlanResult) -> Tuple[List[float], List[float]]:
    """The price of the next kWh in each interval before any daily block fills."""
    buy, sell = list(result.prices.import_price), list(result.prices.export_price)
    for term in result.prices.blocks:
        for step in term.slots:
            if term.export:
                sell[step] -= term.costs[0]
            else:
                buy[step] += term.costs[0]
    return buy, sell


def _schedule(result: PlanResult, labels: Sequence[str]) -> List[Dict[str, Any]]:
    forecast, plan, hours = result.forecast, result.plan, result.forecast.hours
    buy, sell = _shown_prices(result)
    return [{"start": stamp(start), "use_kw": round(load / hours, PLACES), "solar_kw": round(solar / hours, PLACES),
             "charge_kw": round(plan.charge_kw[step], PLACES), "discharge_kw": round(plan.discharge_kw[step], PLACES),
             "import_kw": round(plan.import_kw[step], PLACES), "export_kw": round(plan.export_kw[step], PLACES),
             "solar_switched_off_kw": round(plan.curtail_kw[step], PLACES), "battery_kwh": round(plan.soc_kwh[step], ENERGY_PLACES),
             "import_price": round(buy[step], 6), "export_price": round(sell[step], 6), "action": labels[step]}
            for step, (start, load, solar) in enumerate(zip(forecast.starts, forecast.load_kwh, forecast.pv_kwh))]


def _energy(schedule: Dispatch, hours: float) -> Dict[str, float]:
    return {"imported": round(sum(schedule.import_kw) * hours, ENERGY_PLACES), "exported": round(sum(schedule.export_kw) * hours, ENERGY_PLACES),
            "charged": round(sum(schedule.charge_kw) * hours, ENERGY_PLACES), "discharged": round(sum(schedule.discharge_kw) * hours, ENERGY_PLACES),
            "solar_switched_off": round(sum(schedule.curtail_kw) * hours, ENERGY_PLACES)}


def _battery(result: PlanResult) -> Dict[str, Any]:
    battery, plan, hours = result.battery, result.plan, result.forecast.hours
    drawn = sum(plan.discharge_kw) * hours / battery.one_way_efficiency
    return {"capacity_kwh": battery.capacity_kwh, "charge_kw": battery.charge_kw, "discharge_kw": battery.discharge_kw,
            "round_trip_efficiency": battery.round_trip_efficiency, "minimum_kwh": battery.soc_min_kwh,
            "grid_charging_allowed": battery.grid_charging, "export_from_battery_allowed": battery.battery_export,
            "start_kwh": round(battery.soc_start_kwh, ENERGY_PLACES), "end_kwh": round(plan.soc_kwh[-1], ENERGY_PLACES),
            "default_mode_end_kwh": round(result.default.soc_kwh[-1], ENERGY_PLACES),
            "lowest_kwh": round(min(plan.soc_kwh), ENERGY_PLACES), "highest_kwh": round(max(plan.soc_kwh), ENERGY_PLACES),
            "equivalent_full_cycles": round(drawn / battery.capacity_kwh, 3)}


def _lines(bill: Optional[Bill]) -> List[Dict[str, Any]]:
    return [{key: line[key] for key in ("tariff_id", "name", "quantity", "unit", "rate", "amount")} for line in map(line_dict, bill.lines)] if bill else []


def report(result: PlanResult) -> Dict[str, Any]:
    forecast, hours = result.forecast, result.forecast.hours
    labels = _labels(forecast, result.plan, result.battery)
    return {
        "advice_only": ADVICE_ONLY,
        "period": {"from": stamp(forecast.starts[0]), "to": stamp(_ends(forecast)[-1]), "interval_minutes": forecast.usage.intervals[0].minutes,
                   "intervals": forecast.count, "clock": forecast.usage.clock, "timezone": forecast.usage.timezone},
        "forecasts": {"use": forecast.load_label, "use_kwh": round(sum(forecast.load_kwh), ENERGY_PLACES),
                      "solar": forecast.pv_label, "solar_kwh": round(sum(forecast.pv_kwh), ENERGY_PLACES)},
        "price_lists": [tariff.id for tariff in result.tariffs],
        "plan_is_the_default_mode": result.unchanged,
        "cost_over_the_period": {"covers": COVERS, "currency": result.tariffs[0].currency if result.tariffs else None,
                                 "default_mode": str(result.default_cost), "plan": str(result.plan_cost), "saving": str(result.saving)},
        "demand": list(result.demand),
        **({"demand_reading": DEMAND_READING} if result.demand else {}),
        "battery": _battery(result),
        **({"if_the_battery_may_end_lower": dict(result.run_down)} if result.run_down else {}),
        "energy_kwh": {"default_mode": _energy(result.default, hours), "plan": _energy(result.plan, hours)},
        "actions": _actions(forecast, result.plan, labels),
        "bill_lines": {"default_mode": _lines(result.default_bill), "plan": _lines(result.plan_bill)},
        "schedule": _schedule(result, labels),
        "warnings": list(result.warnings),
    }
