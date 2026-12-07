"""From a schedule to settings Aivy can carry out: time slots for the next 24 hours.

A solver's schedule says how much to charge and discharge in every half hour. The platform takes something
coarser: daily time slots, each "charge until X%" or "discharge down to Y%" at a power, kept for at most a day.
Only two parts of a schedule need a slot: buying from the grid to charge, and discharging to sell. Covering
the home and storing spare solar the battery does by itself.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Sequence

from aivy_mcp.home_energy.site_model import CHARGE, DISCHARGE, SiteFacts, Window
from aivy_mcp.tariffkit.plan_model import Dispatch, Horizon

SETTINGS_HOURS = 24                                    # a forced mode set through Aivy lasts a day at most
MERGE_GAP = timedelta(minutes=60)                      # runs of the same kind this close together are set as one slot
MAX_SLOTS = 6
ACTIVE_KW = 0.05
PERCENT = 100.0
STAMP = "%Y-%m-%d %H:%M"


def _runs(flags: Sequence[bool]) -> list[tuple[int, int]]:
    runs, first = [], None
    for index, flag in enumerate(list(flags) + [False]):
        if flag and first is None:
            first = index
        elif not flag and first is not None:
            runs.append((first, index - 1))
            first = None
    return runs


def _joined(windows: Sequence[Window]) -> list[Window]:
    """Runs of the same kind with only a short gap between them, as one window: charging to the higher of their levels, discharging to the lower."""
    out: list[Window] = []
    for window in sorted(windows, key=lambda item: item.start):
        last = out[-1] if out else None
        if last and last.kind == window.kind and window.start - last.end <= MERGE_GAP:
            level = max(last.soc_pct, window.soc_pct) if window.kind == CHARGE else min(last.soc_pct, window.soc_pct)
            out[-1] = Window(last.kind, last.start, window.end, max(last.power_kw, window.power_kw), level)
        else:
            out.append(window)
    return out


def recommended_windows(plan: Dispatch, forecast: Horizon, facts: SiteFacts) -> tuple:
    """The parts of a schedule a time slot can carry out: buying to charge, and discharging to sell."""
    starts, capacity = forecast.starts, facts.capacity_kwh
    step = timedelta(minutes=forecast.usage.intervals[0].minutes)
    windows = []
    for kind, flags, power in ((CHARGE, [c > ACTIVE_KW and b > ACTIVE_KW for c, b in zip(plan.charge_kw, plan.import_kw)], plan.charge_kw),
                               (DISCHARGE, [d > ACTIVE_KW and s > ACTIVE_KW for d, s in zip(plan.discharge_kw, plan.export_kw)], plan.discharge_kw)):
        for first, last in _runs(flags):
            level = plan.soc_kwh[last] / capacity * PERCENT
            level = min(PERCENT, float(round(level))) if kind == CHARGE else max(facts.forced_floor_pct, float(round(level)))
            windows.append(Window(kind, starts[first], starts[last] + step, min(facts.max_kw, round(max(power[first:last + 1]) + 0.049, 1)), level))
    return tuple(_joined(windows))


def first_day(windows: Sequence[Window], start: datetime) -> tuple[list[Window], list[Window]]:
    """The windows inside the 24 hours one setting lasts, and those after. A window that runs past the 24 hours is cut there.

    Time slots are times of day, so within one setting two of them must never share a time of day: tonight's
    last half hour and tomorrow evening's window would otherwise overlap, and tonight would run on tomorrow's level.
    """
    cut = start + timedelta(hours=SETTINGS_HOURS)
    today: list[Window] = []
    later: list[Window] = []
    for window in windows:
        if window.start >= cut:
            later.append(window)
        elif window.end <= cut:
            today.append(window)
        else:
            today.append(Window(window.kind, window.start, cut, window.power_kw, window.soc_pct))
            later.append(Window(window.kind, cut, window.end, window.power_kw, window.soc_pct))
    return today, later


def fitting(windows: Sequence[Window], start: datetime) -> tuple[tuple, int]:
    """The windows with the first day's kept to what one setting holds (the ones that move the most energy), and how many were left out."""
    today, later = first_day(windows, start)
    if len(today) <= MAX_SLOTS:
        return tuple(windows), 0
    kept = sorted(today, key=lambda w: w.power_kw * (w.end - w.start).total_seconds(), reverse=True)[:MAX_SLOTS]
    return tuple(sorted([*kept, *later], key=lambda w: w.start)), len(today) - MAX_SLOTS


def time_slots(windows: Sequence[Window], facts: SiteFacts, start: datetime) -> list[dict]:
    """The windows of the first day as Aivy time slots, set early by the platform's lag so that they run on time."""
    slots = []
    for window in first_day(windows, start)[0]:
        begin = max(window.start - timedelta(minutes=facts.lag_minutes), start)
        end = window.end - timedelta(minutes=facts.lag_minutes)
        if end <= begin or end - begin >= timedelta(hours=SETTINGS_HOURS):       # the platform refuses a slot that starts and ends at one time
            continue
        slot = {"type": window.kind, "start": begin.strftime("%H:%M"), "end": end.strftime("%H:%M"), "power": int(round(window.power_kw * 1000))}
        slot["target_soc" if window.kind == CHARGE else "stop_soc"] = int(window.soc_pct)
        slots.append(slot)
    return slots


def clipped(windows: Sequence[Window], after: datetime | None = None, before: datetime | None = None) -> list[Window]:
    """The parts of the windows that lie from `after` on and up to `before`."""
    out = []
    for window in windows:
        begin = max(window.start, after) if after else window.start
        end = min(window.end, before) if before else window.end
        if end > begin:
            out.append(Window(window.kind, begin, end, window.power_kw, window.soc_pct))
    return out


def in_words(window: Window) -> str:
    what = (f"charge at up to {window.power_kw:g} kW until {window.soc_pct:g}%" if window.kind == CHARGE
            else f"discharge at {window.power_kw:g} kW down to {window.soc_pct:g}%")
    return f"{window.start.strftime(STAMP)} to {window.end.strftime('%H:%M')}: {what}"


__all__ = ["MAX_SLOTS", "SETTINGS_HOURS", "clipped", "first_day", "fitting", "in_words", "recommended_windows", "time_slots"]
