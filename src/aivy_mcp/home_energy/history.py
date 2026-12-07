"""The home's measured history: what it used, generated, stored and exchanged with the grid.

Read through the same curve endpoint get_curve uses, one local day at a time. Days that are over do not
change, so they are kept on disk beside the profile and read from the platform once.

Sign convention here, fixed in one place because the platform has two: battery power is above zero when
DISCHARGING (as the curve reports it; get_status reports the opposite), and grid import and export are two
separate figures, each zero or above.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Optional, Protocol, Sequence

from aivy_mcp.client import AivyError
from aivy_mcp.home_energy import files
from aivy_mcp.tariffkit.usage import Interval, IntervalUsage

DAYS_AT_ONCE = 4                                       # days read from the platform at the same time: well inside its rate limit
STEP_MINUTES = 5
HALF_HOUR = 30
ROWS_PER_HALF_HOUR = HALF_HOUR // STEP_MINUTES
STEP_HOURS = STEP_MINUTES / 60.0
MIN_SOC_TRAVEL_PCT = 100.0                             # measure the battery only after this much movement each way
MIN_ROUND_TRIP, MAX_ROUND_TRIP = 0.85, 0.97
MAX_DAYS = 35
NIGHT_ENDS_HOUR = 5
MIN_NIGHT_ROWS = 24
MAX_STANDBY_KW = 0.3
SERIES = ("pv", "load", "battery", "soc", "grid_import", "grid_export")
STATUS = re.compile(r"(\d{3}):")                       # the API's status, as AivyError carries it at the start of its message
NOT_THIS_DAY = frozenset({400, 404, 409, 422, 502, 503, 504})    # refusals and vendor timeouts that say "nothing for that day"


class CurveClient(Protocol):
    async def curve(self, site_id: str, range_: str = "1d", day: Optional[str] = None) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class Reading:
    start: datetime                                    # site local time, without a zone
    pv_kw: float
    load_kw: float
    battery_kw: float                                  # above zero: discharging
    import_kw: float
    export_kw: float
    soc_pct: Optional[float]


@dataclass(frozen=True)
class Loaded:
    """The readings of a run of days, and the days that gave nothing."""

    readings: tuple
    days_asked: int
    missing: tuple                                     # ISO dates of past days the platform had no history for

    def note(self) -> Optional[str]:
        if not self.missing:
            return None
        return (f"{len(self.missing)} of the last {self.days_asked} days gave no history (first: {self.missing[0]}): "
                "habits and the battery's figures rest on the days that did")


@dataclass(frozen=True)
class BatteryFacts:
    kwh_per_100_pct: float                             # energy that moves the charge scale from 0 to 100
    round_trip: float
    travel_pct: float                                  # how much movement the figures rest on


def _kw(value: Any) -> float:
    return float(value) / 1000.0 if value is not None else 0.0


def readings_from_curve(curve: Mapping[str, Any]) -> tuple[Reading, ...]:
    """The rows of one curve reply. A row with no load reading has not happened yet (or was never recorded) and is left out."""
    if not isinstance(curve, Mapping) or not isinstance(curve.get("series"), Mapping) or not isinstance(curve.get("local_times"), (list, tuple)):
        raise ValueError("the history reply has no series of readings")
    series, stamps = curve["series"], curve["local_times"]
    if any(not isinstance(series.get(name), (list, tuple)) or len(series[name]) < len(stamps) for name in SERIES):
        raise ValueError("the history lacks, or cuts short, one of: " + ", ".join(SERIES))
    rows = []
    for index, stamp in enumerate(stamps):
        if series["load"][index] is None:
            continue
        soc = series["soc"][index]
        rows.append(Reading(start=datetime.fromisoformat(stamp).replace(tzinfo=None), pv_kw=_kw(series["pv"][index]),
                            load_kw=_kw(series["load"][index]), battery_kw=_kw(series["battery"][index]),
                            import_kw=_kw(series["grid_import"][index]), export_kw=_kw(series["grid_export"][index]),
                            soc_pct=float(soc) if soc is not None else None))
    return tuple(rows)


def _status(error: AivyError) -> Optional[int]:
    found = STATUS.match(str(error))
    return int(found.group(1)) if found else None


async def load(client: CurveClient, site_id: str, days: int, now: datetime, cache: Optional[Path] = None) -> Loaded:
    """The last `days` local days up to `now` (site local time), oldest first. Finished days come from `cache` when they are there.

    A past day the platform has nothing for (the site was connected later, the vendor did not answer for it) is
    left out and counted. The day in progress must answer, and so must the platform itself: a refused key, a
    rate limit or no connection is an error, never a thinner history passed off as the whole.
    """
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"history can cover 1 to {MAX_DAYS} days")
    limit = asyncio.Semaphore(DAYS_AT_ONCE)

    async def one(back: int) -> Optional[tuple]:
        day = (now.date() - timedelta(days=back)).isoformat()
        async with limit:
            try:
                return readings_from_curve(await _day(client, site_id, day, cache, finished=back > 0))
            except AivyError as error:
                if back == 0 or _status(error) not in NOT_THIS_DAY:
                    raise
            except (ValueError, LookupError, TypeError):
                if back == 0:
                    raise ValueError("today's history from the platform cannot be read") from None
            return None

    parts = await asyncio.gather(*(one(back) for back in range(days - 1, -1, -1)))
    missing = tuple((now.date() - timedelta(days=back)).isoformat() for back, part in zip(range(days - 1, -1, -1), parts) if part is None)
    return Loaded(tuple(row for part in parts if part for row in part), days, missing)


async def _day(client: CurveClient, site_id: str, day: str, cache: Optional[Path], finished: bool) -> Mapping[str, Any]:
    kept = cache / f"{day}.json" if cache else None
    if kept and finished and kept.is_file():
        try:
            saved = json.loads(kept.read_text(encoding="utf-8"))
            readings_from_curve(saved)
            return saved
        except (OSError, ValueError, LookupError, TypeError):
            pass                                           # a damaged copy is simply read again
    reply = await client.curve(site_id, "1d", day)
    if kept and finished and len(readings_from_curve(reply)) >= 24 * 60 // STEP_MINUTES - ROWS_PER_HALF_HOUR:
        with contextlib.suppress(OSError):                 # the copy only saves a request next time: a full disk must not stop a plan
            files.write_private(kept, {key: reply[key] for key in ("local_times", "series", "granularity_seconds", "timezone") if key in reply})
    return reply


def _half_hours(readings: Sequence[Reading]) -> list[tuple[datetime, list[Reading]]]:
    """Readings grouped by half hour, keeping only half hours that have every five-minute row."""
    groups: dict[datetime, list[Reading]] = {}
    for row in readings:
        groups.setdefault(row.start.replace(minute=row.start.minute - row.start.minute % HALF_HOUR, second=0, microsecond=0), []).append(row)
    return [(start, rows) for start, rows in sorted(groups.items()) if len(rows) == ROWS_PER_HALF_HOUR]


def consumption(readings: Sequence[Reading], zone: str, standby_kw: float = 0.0) -> IntervalUsage:
    """What the home used, per half hour: the load the platform reports plus the system's own standby draw."""
    intervals = tuple(Interval(start=start, minutes=HALF_HOUR, kwh={"general": sum(row.load_kw + standby_kw for row in rows) * STEP_HOURS})
                      for start, rows in _half_hours(readings))
    if not intervals:
        raise ValueError("the history holds no complete half hour of readings yet")
    return IntervalUsage(intervals=intervals, clock="local", timezone=zone, label="the use measured at the site")


def meter(readings: Sequence[Reading], zone: str) -> IntervalUsage:
    """What a grid meter would have recorded, per half hour: imports on the general register, exports apart."""
    intervals = tuple(Interval(start=start, minutes=HALF_HOUR, kwh={"general": sum(row.import_kw for row in rows) * STEP_HOURS,
                                                                    "export": sum(row.export_kw for row in rows) * STEP_HOURS})
                      for start, rows in _half_hours(readings))
    if not intervals:
        raise ValueError("the history holds no complete half hour of readings yet")
    return IntervalUsage(intervals=intervals, clock="local", timezone=zone, label="grid flows measured at the site (not the retailer's meter)")


def generation(readings: Sequence[Reading], zone: str) -> IntervalUsage:
    """What the solar panels produced, per half hour (kWh on the general register of a series of its own)."""
    intervals = tuple(Interval(start=start, minutes=HALF_HOUR, kwh={"general": sum(row.pv_kw for row in rows) * STEP_HOURS})
                      for start, rows in _half_hours(readings))
    return IntervalUsage(intervals=intervals, clock="local", timezone=zone, label="the solar output measured at the site")


def standby_kw(readings: Sequence[Reading]) -> float:
    """The system's own draw: at night the battery gives a little more than the home is reported to use."""
    extra = sorted(row.battery_kw - row.load_kw for row in readings
                   if row.start.hour < NIGHT_ENDS_HOUR and row.pv_kw == 0 and row.import_kw == 0 and row.battery_kw > 0)
    if len(extra) < MIN_NIGHT_ROWS:
        return 0.0
    return round(min(max(extra[len(extra) // 2], 0.0), MAX_STANDBY_KW), 3)


def lowest_soc(readings: Sequence[Reading]) -> Optional[float]:
    levels = [row.soc_pct for row in readings if row.soc_pct is not None]
    return min(levels) if levels else None


def measured_battery(readings: Sequence[Reading]) -> Optional[BatteryFacts]:
    """Usable energy and round-trip efficiency, from how far the charge scale moved for the energy that went through.

    Figures typed into a platform are often nominal; the first real site had 51.2 kWh configured and moved its
    scale by 100% for 43 kWh. Returns None until the battery has been through enough of its range.
    """
    out_kwh = in_kwh = down = up = 0.0
    for before, after in zip(readings, readings[1:]):
        if before.soc_pct is None or after.soc_pct is None or (after.start - before.start) != timedelta(minutes=STEP_MINUTES):
            continue
        change = after.soc_pct - before.soc_pct
        if before.battery_kw > 0:
            out_kwh += before.battery_kw * STEP_HOURS
        else:
            in_kwh += -before.battery_kw * STEP_HOURS
        down, up = down + max(-change, 0.0), up + max(change, 0.0)
    if down < MIN_SOC_TRAVEL_PCT or up < MIN_SOC_TRAVEL_PCT or not out_kwh or not in_kwh:
        return None
    per_pct_out, per_pct_in = out_kwh / down, in_kwh / up
    return BatteryFacts(kwh_per_100_pct=round((per_pct_out + per_pct_in) / 2 * 100.0, 2),
                        round_trip=round(min(max(per_pct_out / per_pct_in, MIN_ROUND_TRIP), MAX_ROUND_TRIP), 3),
                        travel_pct=round(min(down, up), 1))

