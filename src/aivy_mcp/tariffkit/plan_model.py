"""What a plan is made from and what it consists of: a forecast period, a battery, a site, a schedule."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Sequence, Tuple

from .usage import Interval, IntervalUsage, UsageError, interval_starts

SMALL = 1e-6
MAX_INTERVAL_MINUTES = 60
STAMP = "%Y-%m-%d %H:%M"


class PlanError(ValueError):
    """A plan cannot be made from what was given; the message says what is missing or impossible."""


@dataclass(frozen=True)
class Battery:
    capacity_kwh: float                              # usable energy
    charge_kw: float                                 # on the AC side
    discharge_kw: float
    round_trip_efficiency: float = 0.9
    soc_start_kwh: float = 0.0
    soc_min_kwh: float = 0.0                         # reserve the plan never goes below
    soc_end_kwh: Optional[float] = None              # default: no lower than the default mode would leave it
    grid_charging: bool = True
    battery_export: bool = True
    wear_cost: float = 0.0                           # a hurdle per kWh discharged, in the currency of the prices

    @property
    def one_way_efficiency(self) -> float:
        return math.sqrt(self.round_trip_efficiency)


@dataclass(frozen=True)
class Site:
    export_limit_kw: Optional[float] = None
    import_limit_kw: Optional[float] = None
    power_factor: Optional[float] = None             # turns kW into kVA for demand charges in kVA


@dataclass(frozen=True)
class Horizon:
    """A forecast period: equal intervals, each with the use and the solar output expected in it."""

    usage: IntervalUsage                             # use: kWh on the general register for each interval
    pv_kwh: Tuple[float, ...]
    load_label: str = "forecast of use"
    pv_label: str = "forecast of solar output"

    @property
    def count(self) -> int:
        return len(self.usage.intervals)

    @property
    def hours(self) -> float:
        return self.usage.intervals[0].minutes / 60.0

    @property
    def load_kwh(self) -> Tuple[float, ...]:
        return tuple(interval.kwh["general"] for interval in self.usage.intervals)

    @property
    def starts(self) -> List[datetime]:
        return [interval.start for interval in self.usage.intervals]


@dataclass(frozen=True)
class Dispatch:
    """A schedule: average power in each interval, and the energy in the battery at the end of it."""

    charge_kw: Tuple[float, ...]
    discharge_kw: Tuple[float, ...]
    import_kw: Tuple[float, ...]
    export_kw: Tuple[float, ...]
    curtail_kw: Tuple[float, ...]                    # solar output switched off
    soc_kwh: Tuple[float, ...]


NO_LIMITS = Site()


def stamp(moment: datetime) -> str:
    """A time as a plan shows it; the hour that daylight saving repeats is marked the second time round."""
    return moment.strftime(STAMP) + (" (second time)" if moment.fold else "")


def horizon(start: datetime, minutes: int, load_kwh: Sequence[float], pv_kwh: Sequence[float], clock: str = "wall", timezone: str = "",
            load_label: str = "", pv_label: str = "") -> Horizon:
    """A forecast period of equal intervals from `start`, each with its expected use and solar output in kWh."""
    if not load_kwh or len(load_kwh) != len(pv_kwh):
        raise PlanError(f"the forecasts of use ({len(load_kwh)} intervals) and of solar output ({len(pv_kwh)}) must cover the same intervals")
    if not 0 < minutes <= MAX_INTERVAL_MINUTES:
        raise PlanError(f"intervals must be between 1 and {MAX_INTERVAL_MINUTES} minutes long")
    if not all(math.isfinite(value) and value >= 0 for series in (load_kwh, pv_kwh) for value in series):
        raise PlanError("forecasts of use and of solar output must be numbers, zero or above")
    try:
        starts = interval_starts(start, minutes, len(load_kwh), clock, timezone)
    except UsageError as error:
        raise PlanError(str(error)) from error
    intervals = tuple(Interval(start=stamp, minutes=minutes, kwh={"general": float(value)}) for stamp, value in zip(starts, load_kwh))
    label = load_label or "forecast of use"
    return Horizon(IntervalUsage(intervals=intervals, clock=clock, timezone=timezone, label=label), tuple(float(value) for value in pv_kwh),
                   label, pv_label or "forecast of solar output")


def check_battery(battery: Battery) -> None:
    """Refuse a battery whose figures contradict each other."""
    if not 0 < battery.round_trip_efficiency <= 1:
        raise PlanError("the round-trip efficiency must be above 0 and at most 1 (0.9 for 90%)")
    if battery.capacity_kwh <= 0 or min(battery.charge_kw, battery.discharge_kw) < 0 or battery.wear_cost < 0:
        raise PlanError("the battery needs a capacity above zero, and power limits and a wear cost of zero or above")
    if not 0 <= battery.soc_min_kwh <= battery.capacity_kwh:
        raise PlanError(f"the minimum state of charge ({battery.soc_min_kwh:g} kWh) must lie between zero and the capacity ({battery.capacity_kwh:g} kWh)")
    for name, level in (("starting", battery.soc_start_kwh), ("final", battery.soc_end_kwh)):
        if level is not None and not battery.soc_min_kwh - SMALL <= level <= battery.capacity_kwh + SMALL:
            raise PlanError(f"the {name} state of charge ({level:g} kWh) must lie between the minimum ({battery.soc_min_kwh:g} kWh) "
                            f"and the capacity ({battery.capacity_kwh:g} kWh)")


def check_site(site: Site) -> None:
    if site.power_factor is not None and not 0 < site.power_factor <= 1:
        raise PlanError("the power factor must be above 0 and at most 1")
    if any(limit is not None and limit < 0 for limit in (site.export_limit_kw, site.import_limit_kw)):
        raise PlanError("import and export limits cannot be negative")
