"""Plan a battery for the next two or three days: when to charge, when to discharge, what peak to hold.

Given forecasts of use and of solar output, a battery, and the prices the site pays, this finds the schedule
with the lowest cost and sets it beside what the battery would do left in its default mode (store surplus
solar, discharge to cover use).  It gives advice only: nothing here talks to a device.

The schedule is found by plan_solver.py from the prices plan_prices.py reads off the tariff records.  Both
schedules are then priced by the bill calculator, so the saving reported is the difference between two bills,
not a figure from the optimiser.  Demand charges are reported apart: a peak set in these few days is billed
for a whole month, or for twelve, so it cannot be folded into the cost of the period.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .calc import NO_CREDIT_NOTE, Bill, BillError, Holidays, calculate, money
from .model import Tariff
from .plan_model import NO_LIMITS, SMALL, Battery, Dispatch, Horizon, PlanError, Site, check_battery, check_site, horizon, stamp
from .plan_prices import DemandTerm, PriceModel, price_model
from .quantities import PART_DAYS_NOTE, QuantityError
from .usage import UsageError, interval_starts

HALF_CENT = 0.005                                    # a schedule must lower the bill by this much to replace the default mode
ONE_CENT = Decimal("0.01")
COST_PLACES = 6


@dataclass(frozen=True)
class PlanResult:
    forecast: Horizon
    battery: Battery
    site: Site
    tariffs: Tuple[Tariff, ...]
    prices: PriceModel
    default: Dispatch                                # the battery left in its default mode
    plan: Dispatch
    unchanged: bool                                  # no schedule beats the default mode by a cent: the plan is the default mode
    default_bill: Optional[Bill]                     # the bill calculator's bills, without demand charges; None with a price forecast alone
    plan_bill: Optional[Bill]
    default_cost: Decimal                            # energy and fixed charges for the period, tax included
    plan_cost: Decimal
    default_energy_cost: float                       # per-kWh charges less credits, as the planner counts them
    energy_cost: float
    demand: Tuple[Dict[str, Any], ...]
    warnings: Tuple[str, ...]
    run_down: Optional[Dict[str, Any]] = None        # what the plan would gain if it could end with less charge than the default mode

    @property
    def saving(self) -> Decimal:
        return self.default_cost - self.plan_cost

    def to_dict(self) -> Dict[str, Any]:
        from .plan_report import report
        return report(self)


def simulate_default(forecast: Horizon, battery: Battery, site: Site = NO_LIMITS) -> Dispatch:
    """What a battery does left alone: store surplus solar, discharge to cover use, never charge from the grid."""
    check_battery(battery)
    eta, hours, stored = battery.one_way_efficiency, forecast.hours, battery.soc_start_kwh
    rows: List[Tuple[float, float, float, float, float, float]] = []
    for load, solar in zip(forecast.load_kwh, forecast.pv_kwh):
        surplus = (solar - load) / hours
        charge = max(0.0, min(surplus, battery.charge_kw, (battery.capacity_kwh - stored) / (eta * hours)))
        discharge = max(0.0, min(-surplus, battery.discharge_kw, (stored - battery.soc_min_kwh) * eta / hours))
        spare = max(surplus - charge, 0.0)
        export = spare if site.export_limit_kw is None else min(spare, site.export_limit_kw)
        stored = stored + (eta * charge - discharge / eta) * hours
        rows.append((charge, discharge, max(-surplus - discharge, 0.0), export, spare - export, stored))
    return Dispatch(*(tuple(column) for column in zip(*rows)))


def _block_cost(prices: PriceModel, dispatch: Dispatch, hours: float) -> float:
    total = 0.0
    for term in prices.blocks:
        flows = dispatch.export_kw if term.export else dispatch.import_kw
        left = sum(flows[index] for index in term.slots) * hours
        for size, cost in zip(term.sizes, term.costs):
            used = left if size is None else min(left, size)
            total, left = total + cost * used, left - used
    return total


def energy_cost(prices: PriceModel, dispatch: Dispatch, hours: float) -> float:
    """Per-kWh charges less credits for a schedule, as the planner's objective counts them (tax included)."""
    flat = sum((buy * bought - sell * sold) * hours
               for buy, sell, bought, sold in zip(prices.import_price, prices.export_price, dispatch.import_kw, dispatch.export_kw))
    return flat + _block_cost(prices, dispatch, hours)


def peak(term: DemandTerm, dispatch: Dispatch, power_factor: Optional[float]) -> Tuple[float, int]:
    """The highest demand a schedule sets under one demand charge, in the charge's unit, and the interval it starts in."""
    scale = 1.0 / power_factor if term.unit == "kVA" and power_factor else 1.0
    levels = [(sum(dispatch.import_kw[index] for index in bucket) / len(bucket) * scale, bucket[0]) for bucket in term.buckets]
    highest = max(level for level, _ in levels)
    return highest, next(first for level, first in levels if level == highest)


def total_cost(prices: PriceModel, dispatch: Dispatch, site: Site, hours: float) -> float:
    """What a schedule costs on the bill: energy, and each peak over the months it is billed for."""
    demand = sum(term.cost_per_unit * max(peak(term, dispatch, site.power_factor)[0], term.floor) for term in prices.demands)
    return energy_cost(prices, dispatch, hours) + demand


def _demand_rows(prices: PriceModel, default: Dispatch, plan: Dispatch, forecast: Horizon, site: Site) -> Tuple[Dict[str, Any], ...]:
    rows: List[Dict[str, Any]] = []
    starts = forecast.starts
    for term in prices.demands:
        (before, before_at), (after, after_at) = peak(term, default, site.power_factor), peak(term, plan, site.power_factor)
        monthly = (max(after, term.floor) - max(before, term.floor)) * term.monthly_cost_per_unit
        rows.append({"name": term.name, "key": term.key, "unit": term.unit, "period": term.period,
                     "peak_so_far": term.floor if term.floor_given else None, "floor_counted": term.floor,
                     "default_peak": round(before, 4), "default_peak_at": stamp(starts[before_at]),
                     "plan_peak": round(after, 4), "plan_peak_at": stamp(starts[after_at]),
                     "charge_per_unit_per_month": round(term.monthly_cost_per_unit, 4), "billed_for_months": term.months_billed,
                     "monthly_charge_difference": round(monthly, 2), "difference_over_the_months_billed": round(monthly * term.months_billed, 2)})
    return tuple(rows)


def _bill(tariffs: Sequence[Tariff], forecast: Horizon, dispatch: Dispatch, holidays: Optional[Mapping[str, Holidays]], exports: bool) -> Optional[Bill]:
    """The bill calculator's bill for a schedule, without demand charges (None when only a price forecast was given)."""
    if not tariffs:
        return None
    hours = forecast.hours
    intervals = tuple(replace(interval, kwh={"general": bought * hours, **({"export": sold * hours} if exports else {})})
                      for interval, bought, sold in zip(forecast.usage.intervals, dispatch.import_kw, dispatch.export_kw))
    stripped = [replace(tariff, charges=tuple(charge for charge in tariff.charges if charge.kind != "demand")) for tariff in tariffs]
    try:
        return calculate(stripped, replace(forecast.usage, intervals=intervals), holidays=holidays)
    except BillError as error:
        raise PlanError(str(error)) from error


def _period_cost(tariffs: Sequence[Tariff], forecast: Horizon, schedule: Dispatch, holidays: Optional[Mapping[str, Holidays]], exports: bool,
                 forecast_prices: Optional[PriceModel]) -> Tuple[Optional[Bill], Decimal]:
    """A schedule's bill without demand charges, and its cost for the period once any price forecast is counted in."""
    bill = _bill(tariffs, forecast, schedule, holidays, exports)
    apart = energy_cost(forecast_prices, schedule, forecast.hours) if forecast_prices else 0.0
    return bill, money((bill.total_inc_tax if bill else Decimal(0)) + Decimal(str(round(apart, COST_PLACES))))


def _run_down(plan: Dispatch, freer: Dispatch, plan_cost: Decimal, freer_cost: Decimal, prices: PriceModel, battery: Battery,
              site: Site) -> Optional[Dict[str, Any]]:
    """What ending with less charge than the default mode would be worth, when the rule against it holds the plan back.

    A plan may not end lower than the default mode would, or it could call selling the battery's charge a
    saving.  Where the site refills cheaply the next day that rule costs money, so its price is shown: the
    extra saving, the energy given up, and the price of electricity for refilling below which giving it up
    pays on average (a kWh in the battery takes more than a kWh to put back, which the price allows for).
    Nothing is said when the freer schedule would also move a demand peak: the two costs leave demand out.
    """
    given_up, extra = plan.soc_kwh[-1] - freer.soc_kwh[-1], plan_cost - freer_cost
    moved = any(abs(max(peak(term, plan, site.power_factor)[0], term.floor) - max(peak(term, freer, site.power_factor)[0], term.floor)) > SMALL
                for term in prices.demands)
    if given_up <= SMALL or extra < ONE_CENT or moved:
        return None
    refill = given_up / battery.one_way_efficiency                                       # electricity needed to put the energy back
    return {"plan_ends_with_kwh": round(plan.soc_kwh[-1], 3), "could_end_with_kwh": round(freer.soc_kwh[-1], 3), "energy_given_up_kwh": round(given_up, 3),
            "extra_saving": str(extra), "electricity_to_put_it_back_kwh": round(refill, 3),
            "worth_it_if_a_kwh_can_be_put_back_for_less_than": round(float(extra) / refill, 4)}


def _check_inputs(tariffs: Sequence[Tariff], forecast: Horizon, battery: Battery, site: Site, import_prices: Optional[Sequence[float]],
                  export_prices: Optional[Sequence[float]], peaks_so_far: Mapping[str, float]) -> None:
    if not tariffs and import_prices is None:
        raise PlanError("no price was given: name a price list, a forecast of prices, or both")
    for label, series in (("import", import_prices), ("export", export_prices)):
        if series is not None and len(series) != forecast.count:
            raise PlanError(f"the {label} price forecast has {len(series)} values but the period has {forecast.count} intervals")
    for tariff in tariffs:
        if tariff.unmodelled:
            raise PlanError(f"{tariff.id}: parts of this price list are not modelled, so no plan is made: " + "; ".join(tariff.unmodelled))
    check_battery(battery)
    check_site(site)
    for key, level in peaks_so_far.items():
        if not math.isfinite(level) or level < 0:
            raise PlanError(f"a peak so far must be a number, zero or above: {key}={level}")
    known = sorted({charge.quantity_key() for tariff in tariffs for charge in tariff.charges if charge.kind == "demand"})
    unknown = sorted(set(peaks_so_far) - set(known))
    if unknown:
        raise PlanError(f"a peak so far was given for {', '.join(unknown)}, which no demand charge of these price lists uses; "
                        f"their demand charges are: {', '.join(known) or 'none'}")


def _part_days(forecast: Horizon) -> int:
    """How many calendar days the period touches, when it does not run from one midnight to another (0 when it does)."""
    starts = forecast.starts
    usage = forecast.usage
    end = interval_starts(starts[-1], usage.intervals[-1].minutes, 2, usage.clock, usage.timezone)[-1]
    midnight = (0, 0)
    whole = (starts[0].hour, starts[0].minute) == midnight and (end.hour, end.minute) == midnight
    return 0 if whole else len({start.date() for start in starts})


def _warnings(forecast: Horizon, battery: Battery, prices: PriceModel, default: Dispatch, plan: Dispatch, plan_bill: Optional[Bill],
              notes: Sequence[str], comparable: bool, exports_priced_apart: bool, dearer: Decimal, peak_held: bool,
              run_down: Optional[Mapping[str, Any]]) -> Tuple[str, ...]:
    warnings = ["the plan and its saving hold only if the forecasts of use, solar output and prices come true: work the plan out again as the day unfolds"]
    warnings.extend(prices.warnings)
    warnings.extend(notes)
    if prices.demands:
        warnings.append("demand peaks come from short spikes that a forecast of typical use smooths out: treat the planned peak as a level to hold "
                        "with a live limit on imports, not as a promise; what a lower peak is worth assumes no higher one is set later in the "
                        "months it is billed for")
    if not comparable:
        warnings.append("the default mode would not meet the import limit or the charge wanted at the end, so the two costs are not like for like")
    if dearer > 0 and peak_held:
        warnings.append(f"the plan costs {dearer} more over the period than the default mode, to hold a demand peak down: 'demand' shows what that is worth")
    if plan.soc_kwh[-1] < default.soc_kwh[-1] - SMALL:
        warnings.append(f"the plan ends with {default.soc_kwh[-1] - plan.soc_kwh[-1]:.2f} kWh less in the battery than the default mode would, because a lower "
                        "final charge was asked for: that part of the saving is stored energy used up, not earned")
    if plan.soc_kwh[-1] > default.soc_kwh[-1] + SMALL:
        warnings.append(f"the plan ends with {plan.soc_kwh[-1] - default.soc_kwh[-1]:.2f} kWh more in the battery than the default mode would; "
                        "what that energy cost is in the plan's cost, what it is worth later is not")
    if run_down:
        warnings.append(f"the plan was held to end with as much charge as the default mode would leave ({run_down['plan_ends_with_kwh']:g} kWh). Allowed to run down to "
                        f"{run_down['could_end_with_kwh']:g} kWh it would save {run_down['extra_saving']} more over the period: worth it only if that energy can be put "
                        f"back later with electricity costing less than {run_down['worth_it_if_a_kwh_can_be_put_back_for_less_than']:g} per kWh; set the charge wanted at "
                        "the end to plan that way")
    if battery.wear_cost:
        warnings.append(f"the battery is only cycled where each kWh discharged gains at least {battery.wear_cost:g} (a hurdle against wear); "
                        "the hurdle is not part of the costs shown")
    if plan_bill and _part_days(forecast) and any(line.kind == "fixed" for line in plan_bill.lines):
        warnings.append(f"the period touches {_part_days(forecast)} calendar days without covering them all; daily charges are counted in full "
                        "for each, in both costs, so they do not change the saving")
    if plan_bill:
        warnings.extend(warning for warning in plan_bill.warnings
                        if not warning.endswith(PART_DAYS_NOTE) and not (exports_priced_apart and NO_CREDIT_NOTE in warning))
    return tuple(dict.fromkeys(warnings))


def make_plan(tariffs: Sequence[Tariff], forecast: Horizon, battery: Battery, site: Site = NO_LIMITS, holidays: Optional[Mapping[str, Holidays]] = None,
              peaks_so_far: Optional[Mapping[str, float]] = None, import_prices: Optional[Sequence[float]] = None,
              export_prices: Optional[Sequence[float]] = None) -> PlanResult:
    """The cheapest schedule for the period beside the default mode, each priced by the bill calculator.

    `import_prices` and `export_prices` are forecasts of prices per kWh for each interval, final amounts with
    tax; they stand alone or come on top of the price lists.  `peaks_so_far` gives, by the quantity key of a
    demand charge, the highest demand already set in the month (or in the last twelve).
    """
    from .plan_solver import solve
    _check_inputs(tariffs, forecast, battery, site, import_prices, export_prices, peaks_so_far or {})
    try:
        prices = price_model(tariffs, forecast.usage, holidays, import_prices, export_prices, peaks_so_far)
    except (QuantityError, UsageError) as error:
        raise PlanError(str(error)) from error
    if any(term.unit == "kVA" for term in prices.demands) and not site.power_factor:
        raise PlanError("a demand charge in kVA needs the site's power factor (above 0, at most 1) to turn kW into kVA")
    hours = forecast.hours
    default = simulate_default(forecast, battery, site)
    wanted = default.soc_kwh[-1] if battery.soc_end_kwh is None else battery.soc_end_kwh
    solved, notes = solve(forecast, replace(battery, soc_end_kwh=wanted), site, prices)
    comparable = default.soc_kwh[-1] >= wanted - SMALL and (site.import_limit_kw is None or max(default.import_kw) <= site.import_limit_kw + SMALL)
    gain = total_cost(prices, default, site, hours) - total_cost(prices, solved, site, hours)
    unchanged = comparable and gain < HALF_CENT
    plan = default if unchanged else solved
    held = battery.soc_end_kwh is None and wanted > battery.soc_min_kwh + SMALL and plan.soc_kwh[-1] <= wanted + SMALL
    freer = solve(forecast, replace(battery, soc_end_kwh=battery.soc_min_kwh), site, prices)[0] if held else None
    exports = any(value > 0 for schedule in (default, plan, freer) if schedule for value in schedule.export_kw)
    forecast_prices = price_model((), forecast.usage, None, import_prices, export_prices) if import_prices is not None or export_prices is not None else None
    (default_bill, default_cost), (plan_bill, plan_cost) = (_period_cost(tariffs, forecast, schedule, holidays, exports, forecast_prices)
                                                            for schedule in (default, plan))
    run_down = (_run_down(plan, freer, plan_cost, _period_cost(tariffs, forecast, freer, holidays, exports, forecast_prices)[1], prices, battery, site)
                if freer else None)
    demand = _demand_rows(prices, default, plan, forecast, site)
    warnings = _warnings(forecast, battery, prices, default, plan, plan_bill, notes, comparable, export_prices is not None, plan_cost - default_cost,
                         any(row["monthly_charge_difference"] < 0 for row in demand), run_down)
    return PlanResult(forecast, battery, site, tuple(tariffs), prices, default, plan, unchanged, default_bill, plan_bill, default_cost, plan_cost,
                      energy_cost(prices, default, hours), energy_cost(prices, plan, hours), demand, warnings, run_down)


__all__ = ["Battery", "Dispatch", "Horizon", "PlanError", "PlanResult", "Site", "energy_cost", "horizon", "make_plan", "peak", "simulate_default", "total_cost"]
