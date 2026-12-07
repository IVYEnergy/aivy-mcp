"""Electricity use, in the three forms it arrives in.

- metered intervals (a CSV export from a smart meter or a retailer portal);
- a typical daily shape repeated over a period (for example the pattern a regulator publishes);
- the totals printed on a bill (kWh by period, billed demand), when nothing finer is known.
"""
from __future__ import annotations

import csv
import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from datetime import timezone as fixed_zone
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HALF_HOURS_PER_DAY = 48
DAYS_PER_YEAR = 365
MINUTES_PER_DAY = 1440
FIXED_OFFSET = re.compile(r"[+-]\d{2}:\d{2}")
MIN_SHARE_OF_USUAL_GAP = 0.8                         # at least this share of the gaps must be the usual one
TIME_COLUMNS = ("start", "timestamp", "time", "datetime")
CSV_REGISTERS = {
    "kwh": "general", "import_kwh": "general", "general_kwh": "general", "export_kwh": "export",
    "controlled_load_kwh": "controlled_load_1", "controlled_load_1_kwh": "controlled_load_1", "controlled_load_2_kwh": "controlled_load_2",
    "controlled_load_tou_kwh": "controlled_load_tou",
}


class UsageError(ValueError):
    """Usage data is missing something a calculation needs, or cannot be read."""


@dataclass(frozen=True)
class Interval:
    start: datetime                                  # clock time without a zone; the series says which clock
    minutes: int
    kwh: Mapping[str, float]                         # by register: general, export, controlled_load_1, ...
    kvarh: Optional[float] = None                    # reactive energy on the general register, if metered
    kva: Optional[float] = None                      # apparent power, if metered directly


@dataclass(frozen=True)
class IntervalUsage:
    intervals: Tuple[Interval, ...]
    clock: str = "wall"                              # wall: already on the tariff's clock | local | standard | +10:00
    timezone: str = ""
    label: str = ""
    synthetic: bool = False                          # true when built from a typical shape, not from a meter


@dataclass(frozen=True)
class SummaryUsage:
    start: date
    end: date                                        # last day included
    quantities: Mapping[str, float]                  # e.g. {"general": 720} or {"general.peak": 100, "general.offpeak": 300}
    label: str = ""


Usage = Union[IntervalUsage, SummaryUsage]


def scaled_shape(shape: Sequence[float], annual_kwh: float) -> List[float]:
    """The same daily shape, resized so that 365 such days add up to `annual_kwh`."""
    total = float(sum(shape))
    if total <= 0:
        raise UsageError("a daily shape must contain some usage")
    return [value * annual_kwh / DAYS_PER_YEAR / total for value in shape]


def from_daily_shape(shape: Sequence[float], start: date, end: date, register: str = "general", label: str = "") -> IntervalUsage:
    """Repeat one day's half-hourly kWh over every day from `start` to `end`, on the tariff's own clock."""
    if len(shape) != HALF_HOURS_PER_DAY:
        raise UsageError(f"a daily shape needs {HALF_HOURS_PER_DAY} half-hourly values, got {len(shape)}")
    if end < start:
        raise UsageError("the end date is before the start date")
    intervals: List[Interval] = []
    for offset in range((end - start).days + 1):
        midnight = datetime.combine(start + timedelta(days=offset), datetime.min.time())
        intervals.extend(Interval(start=midnight + timedelta(minutes=30 * slot), minutes=30, kwh={register: float(value)}) for slot, value in enumerate(shape))
    return IntervalUsage(intervals=tuple(intervals), clock="wall", label=label, synthetic=True)


def combine(first: IntervalUsage, second: IntervalUsage) -> IntervalUsage:
    """Two series over the same intervals (for example general use and controlled load) as one."""
    if [i.start for i in first.intervals] != [i.start for i in second.intervals] or first.clock != second.clock:
        raise UsageError("only series with identical intervals and clocks can be combined")
    merged = tuple(replace(a, kwh={**a.kwh, **b.kwh}) for a, b in zip(first.intervals, second.intervals))
    return replace(first, intervals=merged, label=" + ".join(part for part in (first.label, second.label) if part))


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise UsageError(f"unknown time zone {name!r}") from error


def standard_offset(zone_name: str) -> timedelta:
    """A zone's offset from UTC when daylight saving is not in force."""
    zone = _zone(zone_name)
    offsets = [zone.utcoffset(datetime(2026, month, 1)) for month in (1, 7)]
    return min(offset for offset in offsets if offset is not None)


def _clock_zone(clock: str, zone_name: str) -> Union[ZoneInfo, fixed_zone]:
    """The zone a clock setting stands for: the place's local time, its standard time, or a fixed offset."""
    if clock == "local":
        return _zone(zone_name)
    if clock == "standard":
        return fixed_zone(standard_offset(zone_name))
    if not FIXED_OFFSET.fullmatch(clock):
        raise UsageError(f"the clock must be local, standard or an offset such as +10:00, not {clock!r}")
    sign = -1 if clock.startswith("-") else 1
    hours, minutes = clock[1:].split(":")
    return fixed_zone(sign * timedelta(hours=int(hours), minutes=int(minutes)))


def _instant(stamp: datetime, zone: Union[ZoneInfo, fixed_zone]) -> datetime:
    return stamp.replace(tzinfo=zone).astimezone(fixed_zone.utc)


def _number(text: Optional[str], column: str, row: int) -> float:
    if text is None:
        raise UsageError(f"row {row}: missing a value in column {column}")
    try:
        value = float(text) if text.strip() else 0.0
    except ValueError as error:
        raise UsageError(f"row {row}: {column} is not a number ({text!r})") from error
    if not math.isfinite(value):
        raise UsageError(f"row {row}: {column} is not a number ({text!r})")
    if value < 0:
        raise UsageError(f"row {row}: {column} is negative ({text!r})")
    return value


def _stamps(rows: Sequence[Mapping[str, str]], zone: Union[ZoneInfo, fixed_zone], column: str = "start") -> List[datetime]:
    """Each row's start on the declared clock.  In local time the hour repeated when daylight saving ends is
    told apart by its position in the file (second pass gets fold=1)."""
    stamps: List[datetime] = []
    second_pass = False
    for number, row in enumerate(rows, start=2):
        text = row.get(column)
        try:
            stamp = datetime.fromisoformat((text or "").strip())
        except ValueError as error:
            raise UsageError(f"row {number}: {column} is not a date and time ({text!r})") from error
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(zone).replace(tzinfo=None)
        ambiguous = isinstance(zone, ZoneInfo) and zone.utcoffset(stamp.replace(fold=0)) != zone.utcoffset(stamp.replace(fold=1))
        second_pass = ambiguous and (second_pass or (bool(stamps) and stamp <= stamps[-1].replace(fold=0)))
        stamps.append(stamp.replace(fold=1) if second_pass else stamp)
    return stamps


def _interval_minutes(stamps: Sequence[datetime], zone: Union[ZoneInfo, fixed_zone]) -> int:
    """The interval length: the usual gap between rows.  Rows must be in order, and every gap a multiple of it."""
    instants = [_instant(stamp, zone) for stamp in stamps]
    gaps = [int((later - earlier).total_seconds() // 60) for earlier, later in zip(instants, instants[1:])]
    if not gaps:
        raise UsageError("one row is not enough to tell the interval length; pass it explicitly")
    for row, gap in enumerate(gaps, start=3):
        if gap <= 0:
            raise UsageError(f"row {row}: its timestamp appears twice or out of order")
    usual, count = Counter(gaps).most_common(1)[0]
    if not 0 < usual <= 60 or count < MIN_SHARE_OF_USUAL_GAP * len(gaps) or any(gap % usual for gap in gaps):
        raise UsageError(f"cannot tell the interval length: the gaps between rows are {sorted(set(gaps))[:6]} minutes; "
                         "fix the file or give the interval length explicitly")
    return usual


def read_interval_csv(path: Path, clock: str, timezone: str, minutes: int = 0) -> IntervalUsage:
    """Read metered intervals from a CSV with a `start` column and `kwh` (optionally export_kwh, kvarh, kva, ...).

    `clock` says how the timestamps were written: "local" (the place's clock, daylight saving included),
    "standard" (the place's own standard time all year) or a fixed offset.  Australian NEM12 meter files are on
    market time, +10:00, in every state.  Timestamps that carry their own offset are moved onto that clock.
    """
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    if not rows or "start" not in rows[0]:
        raise UsageError("the CSV needs a header row with a 'start' column")
    registers = {column: register for column, register in CSV_REGISTERS.items() if column in rows[0]}
    if "general" not in registers.values():
        raise UsageError("the CSV needs a usage column named kwh (or import_kwh)")
    zone = _clock_zone(clock, timezone)
    stamps = _stamps(rows, zone)
    own_lengths = "minutes" in rows[0]
    if not own_lengths:
        usual = _interval_minutes(stamps, zone) if len(stamps) > 1 or not minutes else minutes
        minutes = minutes or usual
    intervals: List[Interval] = []
    for number, (row, stamp) in enumerate(zip(rows, stamps), start=2):
        length = int(_number(row.get("minutes"), "minutes", number)) if own_lengths else minutes
        if length <= 0:
            raise UsageError(f"row {number}: minutes must be above zero")
        kwh = {register: _number(row.get(column), column, number) for column, register in registers.items()}
        extra: Dict[str, float] = {name: _number(row.get(name), name, number) for name in ("kvarh", "kva") if (row.get(name) or "").strip()}
        intervals.append(Interval(start=stamp, minutes=length, kwh=kwh, **extra))
    return IntervalUsage(intervals=tuple(intervals), clock=clock, timezone=timezone, label=Path(path).name)


def read_timed_rows(path: Path, clock: str, timezone: str) -> Tuple[List[datetime], int, List[Dict[str, str]]]:
    """Any CSV with one row per interval: the moment each row starts (in UTC), the interval length in minutes, and the rows.

    The time column may be called start, timestamp, time or datetime; `clock` says how it was written, as for
    read_interval_csv.  Rows must be in order and evenly spaced (rows may be missing, not misplaced).
    """
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    column = next((name for name in TIME_COLUMNS if rows and name in rows[0]), "")
    if not column:
        raise UsageError(f"{Path(path).name}: the CSV needs a header row with a time column named one of: {', '.join(TIME_COLUMNS)}")
    zone = _clock_zone(clock, timezone)
    stamps = _stamps(rows, zone, column)
    return [_instant(stamp, zone) for stamp in stamps], _interval_minutes(stamps, zone), rows


def on_tariff_clock(usage: IntervalUsage, tariff_timezone: str, tariff_clock: str) -> Tuple[Interval, ...]:
    """The intervals with their start times restated on the clock a tariff defines its windows in."""
    if usage.clock == "wall":
        return usage.intervals
    if not usage.timezone:
        raise UsageError("metered usage needs a time zone to be placed on a tariff's clock")
    source = _clock_zone(usage.clock, usage.timezone)
    target = _clock_zone(tariff_clock, tariff_timezone)
    if source == target:
        return usage.intervals
    return tuple(replace(i, start=i.start.replace(tzinfo=source).astimezone(target).replace(tzinfo=None)) for i in usage.intervals)


def minutes_between(usage: IntervalUsage, first_day: date, last_day: date) -> int:
    """Minutes from the start of `first_day` to the end of `last_day` on the usage's own clock.

    A local day is 23 or 25 hours long when daylight saving starts or ends, which this takes into account.
    """
    start, end = datetime.combine(first_day, time.min), datetime.combine(last_day + timedelta(days=1), time.min)
    if usage.clock != "local" or not usage.timezone:
        return int((end - start).total_seconds() // 60)
    zone = _zone(usage.timezone)
    return int((_instant(end, zone) - _instant(start, zone)).total_seconds() // 60)


def interval_starts(start: datetime, minutes: int, count: int, clock: str = "wall", timezone: str = "") -> List[datetime]:
    """`count` interval start times, `minutes` apart, written on a clock.

    On a local clock the hour that daylight saving skips or repeats is skipped or repeated here too, so the
    intervals stay evenly spaced in real time.  On the "wall" clock the times are simply counted up.
    """
    step = timedelta(minutes=minutes)
    if clock == "wall":
        return [start + step * index for index in range(count)]
    zone = _clock_zone(clock, timezone)
    first = _instant(start, zone)
    return [(first + step * index).astimezone(zone).replace(tzinfo=None) for index in range(count)]


def instants(usage: IntervalUsage, fallback_zone: str = "") -> List[datetime]:
    """The moment each interval starts, in UTC (a "wall" clock is read as local time in `fallback_zone`)."""
    zone = _zone(fallback_zone) if usage.clock == "wall" else _clock_zone(usage.clock, usage.timezone or fallback_zone)
    return [_instant(interval.start, zone) for interval in usage.intervals]
