"""The cheapest schedule for a battery over a forecast period, found as a linear programme solved by HiGHS.

For every interval the unknowns are the energy charged, discharged, bought, sold, and solar output switched
off, and the energy left in the battery.  They must balance (what comes in equals what goes out), follow the
battery (losses on the way in and on the way out, power and capacity limits) and keep the site's limits.
The cost is the bill as plan_prices.py states it: a price for each kWh bought and sold, blocks that fill up
during a day, and a price for the highest demand.

Where selling could pay more than buying costs, or where buying is paid for, a yes/no variable stops the
schedule from buying and selling (or charging and discharging) in the same interval.

Among schedules of equal cost, tiny extra costs pick the one that behaves most like a battery left alone:
use solar first, the battery next and the grid last, and never cycle or switch off solar for nothing.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Sequence, Tuple

from .plan_model import Battery, Dispatch, Horizon, PlanError, Site
from .plan_prices import PriceModel

TIE_SHARE = 1e-4                                     # tie-breakers, as a share of the highest price in the period
TIE_FLOOR = 1e-6
TIE_CEILING = 1e-4                                   # so that one price spike does not put a real hurdle on every cycle
CYCLING_TIES = 2.0                                   # a kWh discharged costs this many ties: more than deferring a purchase can gain
CURTAIL_TIES = 1.5                                   # switching off a kWh: dearer than exporting it for nothing, cheaper than cycling it
SWITCH_MARGIN_TIES = 10.0                            # prices closer than this get a yes/no variable
SOLVER_SECONDS = 60.0
RELATIVE_GAP = 1e-7
NOISE_KWH = 1e-7                                     # below this, a flow is rounding left by the solver

Term = Tuple[int, float]
Row = Tuple[Sequence[Term], float, float]


@dataclass(frozen=True)
class _Layout:
    """Where each unknown sits in the solver's vector."""

    steps: int
    block_start: Tuple[int, ...]                     # first column of each block term
    demand_start: int
    either: Dict[int, int]                           # interval -> column of its buy-or-sell switch
    both: Dict[int, int]                             # interval -> column of its charge-or-discharge switch
    size: int

    def charge(self, step: int) -> int:
        return step

    def discharge(self, step: int) -> int:
        return self.steps + step

    def bought(self, step: int) -> int:
        return 2 * self.steps + step

    def sold(self, step: int) -> int:
        return 3 * self.steps + step

    def spilled(self, step: int) -> int:
        return 4 * self.steps + step

    def stored(self, step: int) -> int:
        return 5 * self.steps + step


@dataclass(frozen=True)
class _Limits:
    charge: float                                    # kWh per interval
    discharge: float
    bought: Tuple[float, ...]
    sold: Tuple[float, ...]


def _limits(forecast: Horizon, battery: Battery, site: Site) -> _Limits:
    """The most that can be charged, discharged, bought and sold in each interval, in kWh.

    Buying is capped at the load plus full charging and selling at the solar output plus full discharging:
    no schedule that does not buy and sell at once needs more.
    """
    hours = forecast.hours
    charge, discharge = battery.charge_kw * hours, battery.discharge_kw * hours
    bought: List[float] = []
    sold: List[float] = []
    for load, solar in zip(forecast.load_kwh, forecast.pv_kwh):
        buy = load + charge if battery.grid_charging else max(load - solar, 0.0)
        sell = solar + discharge if battery.battery_export else max(solar - load, 0.0)
        bought.append(buy if site.import_limit_kw is None else min(buy, site.import_limit_kw * hours))
        sold.append(sell if site.export_limit_kw is None else min(sell, site.export_limit_kw * hours))
    return _Limits(charge, discharge, tuple(bought), tuple(sold))


def _tie(prices: PriceModel) -> float:
    highest = max([abs(price) for price in prices.import_price + prices.export_price] + [abs(cost) for term in prices.blocks for cost in term.costs])
    return min(max(highest * TIE_SHARE, TIE_FLOOR), TIE_CEILING)


def _layout(forecast: Horizon, battery: Battery, prices: PriceModel, limits: _Limits, tie: float) -> _Layout:
    """Number the unknowns, giving a yes/no variable to each interval that needs one."""
    steps = forecast.count
    cheapest_buy, best_sell = list(prices.import_price), list(prices.export_price)
    for term in prices.blocks:
        for step in term.slots:
            if term.export:
                best_sell[step] += max(-cost for cost in term.costs)
            else:
                cheapest_buy[step] += min(term.costs)
    margin = SWITCH_MARGIN_TIES * tie
    column = 6 * steps
    block_start: List[int] = []
    for term in prices.blocks:
        block_start.append(column)
        column += len(term.costs)
    demand_start = column
    column += len(prices.demands)
    either: Dict[int, int] = {}
    both: Dict[int, int] = {}
    lossy = battery.round_trip_efficiency < 1.0
    for step in range(steps):
        if best_sell[step] > cheapest_buy[step] - margin and limits.bought[step] > 0 and limits.sold[step] > 0:
            either[step] = column
            column += 1
        if lossy and cheapest_buy[step] < margin and limits.charge > 0 and limits.discharge > 0:
            both[step] = column
            column += 1
    return _Layout(steps, tuple(block_start), demand_start, either, both, column)


def _rows(forecast: Horizon, battery: Battery, site: Site, prices: PriceModel, limits: _Limits, where: _Layout) -> List[Row]:
    hours, eta = forecast.hours, battery.one_way_efficiency
    rows: List[Row] = []
    for step, (load, solar) in enumerate(zip(forecast.load_kwh, forecast.pv_kwh)):
        rows.append(([(where.bought(step), 1.0), (where.discharge(step), 1.0), (where.sold(step), -1.0), (where.charge(step), -1.0),
                      (where.spilled(step), -1.0)], load - solar, load - solar))
        carried = [(where.stored(step - 1), -1.0)] if step else []
        start = 0.0 if step else battery.soc_start_kwh
        rows.append(([(where.stored(step), 1.0), (where.charge(step), -eta), (where.discharge(step), 1.0 / eta), *carried], start, start))
    for term, first in zip(prices.blocks, where.block_start):
        flow = where.sold if term.export else where.bought
        rows.append(([(first + number, 1.0) for number in range(len(term.costs))] + [(flow(step), -1.0) for step in term.slots], 0.0, 0.0))
    for number, demand in enumerate(prices.demands):
        scale = 1.0 / site.power_factor if demand.unit == "kVA" and site.power_factor else 1.0
        for bucket in demand.buckets:
            share = scale / (len(bucket) * hours)
            rows.append(([(where.bought(step), share) for step in bucket] + [(where.demand_start + number, -1.0)], float("-inf"), 0.0))
    for step, switch in where.either.items():
        rows.append(([(where.bought(step), 1.0), (switch, -limits.bought[step])], float("-inf"), 0.0))
        rows.append(([(where.sold(step), 1.0), (switch, limits.sold[step])], float("-inf"), limits.sold[step]))
    for step, switch in where.both.items():
        rows.append(([(where.charge(step), 1.0), (switch, -limits.charge)], float("-inf"), 0.0))
        rows.append(([(where.discharge(step), 1.0), (switch, limits.discharge)], float("-inf"), limits.discharge))
    return rows


def _bounds(forecast: Horizon, battery: Battery, prices: PriceModel, limits: _Limits, where: _Layout) -> Tuple[List[float], List[float]]:
    lower, upper = [0.0] * where.size, [float("inf")] * where.size
    last = where.steps - 1
    for step, solar in enumerate(forecast.pv_kwh):
        upper[where.charge(step)], upper[where.discharge(step)] = limits.charge, limits.discharge
        upper[where.bought(step)], upper[where.sold(step)], upper[where.spilled(step)] = limits.bought[step], limits.sold[step], solar
        lower[where.stored(step)], upper[where.stored(step)] = battery.soc_min_kwh, battery.capacity_kwh
    lower[where.stored(last)] = max(battery.soc_min_kwh, battery.soc_end_kwh or 0.0)
    for term, first in zip(prices.blocks, where.block_start):
        for number, size in enumerate(term.sizes):
            upper[first + number] = float("inf") if size is None else size
    for number, demand in enumerate(prices.demands):
        lower[where.demand_start + number] = demand.floor
    for switch in list(where.either.values()) + list(where.both.values()):
        upper[switch] = 1.0
    return lower, upper


def _costs(battery: Battery, prices: PriceModel, where: _Layout, tie: float) -> List[float]:
    cost = [0.0] * where.size
    for step in range(where.steps):
        sooner = tie * (where.steps - step) / where.steps                              # the grid last: buy and sell as late as cost allows
        cost[where.bought(step)] = prices.import_price[step] + sooner
        cost[where.sold(step)] = -prices.export_price[step] + sooner
        cost[where.discharge(step)] = battery.wear_cost + CYCLING_TIES * tie
        cost[where.spilled(step)] = CURTAIL_TIES * tie
    for term, first in zip(prices.blocks, where.block_start):
        for number, block_cost in enumerate(term.costs):
            cost[first + number] = block_cost
    for number, demand in enumerate(prices.demands):
        cost[where.demand_start + number] = demand.cost_per_unit
    return cost


def _run(cost: Sequence[float], rows: Sequence[Row], lower: Sequence[float], upper: Sequence[float], whole: Sequence[int]) -> Any:
    """Hand the programme to HiGHS through scipy."""
    try:
        import numpy as np
        from scipy.optimize import Bounds, LinearConstraint, milp
        from scipy.sparse import coo_matrix
    except ImportError as error:
        raise PlanError("the planner needs the scipy package: python3 -m pip install scipy") from error
    entries = [(number, column, value) for number, (terms, _, _) in enumerate(rows) for column, value in terms]
    matrix = coo_matrix(([value for _, _, value in entries], ([number for number, _, _ in entries], [column for _, column, _ in entries])),
                        shape=(len(rows), len(cost))).tocsr()
    integrality = np.zeros(len(cost))
    integrality[list(whole)] = 1
    constraint = LinearConstraint(matrix, np.array([low for _, low, _ in rows]), np.array([high for _, _, high in rows]))
    return milp(c=np.array(cost), constraints=constraint, integrality=integrality, bounds=Bounds(np.array(lower), np.array(upper)),
                options={"time_limit": SOLVER_SECONDS, "mip_rel_gap": RELATIVE_GAP})


def _clean(value: float) -> float:
    return 0.0 if value < NOISE_KWH else float(value)


def _dispatch(values: Sequence[float], forecast: Horizon, battery: Battery, where: _Layout) -> Dispatch:
    """The solver's answer as a schedule: rounding removed, flows netted, the battery's energy worked out again from the flows."""
    hours, eta, stored = forecast.hours, battery.one_way_efficiency, battery.soc_start_kwh
    rows: List[Tuple[float, float, float, float, float, float]] = []
    for step in range(where.steps):
        charge, discharge = _clean(values[where.charge(step)]), _clean(values[where.discharge(step)])
        if eta == 1.0:
            charge, discharge = max(charge - discharge, 0.0), max(discharge - charge, 0.0)
        bought, sold = _clean(values[where.bought(step)]), _clean(values[where.sold(step)])
        bought, sold = _clean(bought - sold), _clean(sold - bought)
        stored = min(max(stored + eta * charge - discharge / eta, battery.soc_min_kwh), battery.capacity_kwh)
        rows.append((charge / hours, discharge / hours, bought / hours, sold / hours, _clean(values[where.spilled(step)]) / hours, stored))
    return Dispatch(*(tuple(column) for column in zip(*rows)))


def solve(forecast: Horizon, battery: Battery, site: Site, prices: PriceModel) -> Tuple[Dispatch, Tuple[str, ...]]:
    """The cheapest schedule under `prices`, and any note about how the search ended."""
    limits = _limits(forecast, battery, site)
    tie = _tie(prices)
    where = _layout(forecast, battery, prices, limits, tie)
    lower, upper = _bounds(forecast, battery, prices, limits, where)
    whole = list(where.either.values()) + list(where.both.values())
    result = _run(_costs(battery, prices, where, tie), _rows(forecast, battery, site, prices, limits, where), lower, upper, whole)
    if result.x is None:
        if result.status == 2:
            raise PlanError("no schedule keeps all the limits given: check the import limit, the minimum charge and the charge wanted at the end")
        raise PlanError(f"the solver stopped without a schedule: {result.message}")
    notes = () if result.status == 0 else ("the search for the cheapest schedule stopped at its time limit; the schedule keeps every limit but a cheaper one may exist",)
    return _dispatch(result.x, forecast, battery, where), notes
