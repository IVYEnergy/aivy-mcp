"""What the home's battery does on a given set of Aivy settings.

The battery covers the home and stores spare solar (self-consumption); inside a forced window it charges or
discharges at the set power instead. Replaying a set of windows against a forecast of use and solar says what
those settings would cost, so that a recommendation is judged as it would really run on the device, not as an
idealised schedule. Checked against the first real site: on five measured days the replayed evening export was
within 3% of the meter.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Optional, Sequence

CHARGE, DISCHARGE = "charge", "discharge"
MINUTES_PER_DAY = 1440
PERCENT = 100.0


@dataclass(frozen=True)
class SiteFacts:
    capacity_kwh: float                               # energy for 100% of the battery's charge scale
    max_kw: float                                     # the most the battery charges or discharges at
    round_trip: float
    export_limit_kw: Optional[float]                  # the most the site sends to the grid
    forced_floor_pct: float                           # a forced discharge never goes below this (the platform's floor)
    self_use_floor_pct: float                         # how low the battery goes on its own when covering the home
    lag_minutes: int = 0                              # the platform starts and ends a timed instruction about this late


@dataclass(frozen=True)
class Window:
    kind: str                                         # charge | discharge
    start: datetime                                   # site local time, when it really begins
    end: datetime
    power_kw: float
    soc_pct: float                                    # charge: stop at this level; discharge: stop at this level


@dataclass(frozen=True)
class Flows:
    charge_kw: tuple
    discharge_kw: tuple
    import_kw: tuple
    export_kw: tuple
    curtail_kw: tuple
    soc_kwh: tuple


def _active(windows: Sequence[Window], moment: datetime) -> Optional[Window]:
    return next((window for window in windows if window.start <= moment < window.end), None)


def _step(load: float, solar: float, stored: float, window: Optional[Window], facts: SiteFacts, hours: float) -> tuple:
    """Charge and discharge power for one interval, before the export limit is applied."""
    eta = math.sqrt(facts.round_trip)
    capacity = facts.capacity_kwh
    room = max(capacity - stored, 0.0) / (eta * hours)
    spare = solar - load
    if window and window.kind == CHARGE and stored < capacity * window.soc_pct / PERCENT:
        to_target = max(capacity * window.soc_pct / PERCENT - stored, 0.0) / (eta * hours)
        forced = min(window.power_kw, facts.max_kw, to_target)
        return max(forced, min(max(spare, 0.0), facts.max_kw, room)), 0.0     # spare solar beyond the set power still goes in
    floor = max(window.soc_pct, facts.forced_floor_pct) if window else facts.self_use_floor_pct
    if window and window.kind == DISCHARGE and stored > capacity * floor / PERCENT:
        return 0.0, min(window.power_kw, facts.max_kw, (stored - capacity * floor / PERCENT) * eta / hours)
    if window and window.kind == DISCHARGE:
        floor = facts.self_use_floor_pct                 # the window has done its work: the battery is back to covering the home
    available = max(stored - capacity * floor / PERCENT, 0.0) * eta / hours
    return max(0.0, min(spare, facts.max_kw, room)), max(0.0, min(-spare, facts.max_kw, available))


def simulate(starts: Sequence[datetime], hours: float, load_kw: Sequence[float], solar_kw: Sequence[float], facts: SiteFacts,
             windows: Sequence[Window], soc_start_kwh: float) -> Flows:
    """The site over a run of equal intervals: average power in each, and the energy in the battery at the end of it."""
    eta = math.sqrt(facts.round_trip)
    stored = min(max(soc_start_kwh, 0.0), facts.capacity_kwh)
    rows = []
    for moment, load, solar in zip(starts, load_kw, solar_kw):
        charge, discharge = _step(load, solar, stored, _active(windows, moment), facts, hours)
        net = load - solar + charge - discharge                               # above zero: taken from the grid
        limit = facts.export_limit_kw
        if limit is not None and discharge > 0 and -net > limit:              # the inverter cannot push more out: the battery gives less
            discharge = max(discharge - (-net - limit), 0.0)
            net = load - solar + charge - discharge
        bought, spare = max(net, 0.0), max(-net, 0.0)
        sold = spare if limit is None else min(spare, limit)
        stored = min(max(stored + (eta * charge - discharge / eta) * hours, 0.0), facts.capacity_kwh)
        rows.append((charge, discharge, bought, sold, spare - sold, stored))
    return Flows(*(tuple(column) for column in zip(*rows))) if rows else Flows((), (), (), (), (), ())


def _minutes(text: Any) -> int:
    hour, _, minute = str(text).partition(":")
    value = int(hour) * 60 + int(minute or 0)
    if not 0 <= value <= MINUTES_PER_DAY:
        raise ValueError(f"a time slot's time must look like 18:30, not {text!r}")
    return value


def daily_windows(slots: Sequence[Mapping[str, Any]], first_day: date, days: int, lag_minutes: int = 0) -> tuple:
    """Aivy time slots (repeated every day, as a forced mode keeps them) as the windows the device really runs."""
    windows = []
    for slot in slots:
        kind = str(slot.get("type", ""))
        if kind not in (CHARGE, DISCHARGE):
            continue                                                           # a hold or an unknown type is not replayed
        begin, finish = _minutes(slot["start"]), _minutes(slot["end"])
        level = slot.get("target_soc") if kind == CHARGE else slot.get("stop_soc")
        level = float(level) if level is not None else (PERCENT if kind == CHARGE else 0.0)
        for offset in range(-1, days + 1):
            midnight = datetime.combine(first_day + timedelta(days=offset), datetime.min.time())
            start = midnight + timedelta(minutes=begin + lag_minutes)
            end = midnight + timedelta(minutes=finish + lag_minutes + (MINUTES_PER_DAY if finish <= begin else 0))
            windows.append(Window(kind, start, end, float(slot.get("power") or 0.0) / 1000.0, level))
    return tuple(sorted(windows, key=lambda window: window.start))


def rule_slots(rules: Sequence[Mapping[str, Any]]) -> Optional[list]:
    """The time slots a strategy's rules amount to, when every rule is a fixed daily window; None when they are not."""
    slots = []
    for rule in rules:
        then = rule.get("then") or {}
        hours = [c for c in rule.get("when") or () if c.get("metric") == "hour" and c.get("operator") == "between"]
        others = [c for c in rule.get("when") or () if c.get("metric") != "hour"]
        if then.get("action") not in (CHARGE, DISCHARGE) or len(hours) != 1 or any(c.get("metric") != "soc" for c in others):
            return None
        low, high = float(hours[0]["low"]), float(hours[0]["high"])
        slot = {"type": then["action"], "start": _clock(low), "end": _clock(high), "power": then.get("power_w") or 0}
        slot["target_soc" if then["action"] == CHARGE else "stop_soc"] = then.get("target_soc" if then["action"] == CHARGE else "stop_soc")
        slots.append(slot)
    return slots


def _clock(hour: float) -> str:
    minutes = int(round(hour * 60)) % MINUTES_PER_DAY
    return f"{minutes // 60:02d}:{minutes % 60:02d}"
