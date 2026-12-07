"""From usage to billable quantities: the kWh that fall under each charge and the demand each charge bills.

Pricing happens in calc.py; this module only measures.  It works from metered intervals (every interval is
placed in the charge whose time window holds it) or from the totals printed on a bill.

Two clocks are kept apart on purpose.  The bill period, and everything counted per day, month or year, follows
the days of the meter data as supplied.  Time windows are matched on the tariff's own clock.
"""
from __future__ import annotations

import calendar
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .model import Charge, Tariff
from .usage import Interval, IntervalUsage, SummaryUsage, Usage, minutes_between, on_tariff_clock

SATURDAY = 5
ROLLING_MONTHS = 12
MONTHS_PER_QUARTER = 3
DAYS_PER_YEAR = 365
QUANTITY_PLACES = 6
SPLIT_TOLERANCE_KWH = 0.5                            # a printed total may differ from its printed parts by rounding
SPLIT_TOLERANCE_SHARE = 0.001
PRORATION_SPREAD = 0.04                              # retailers share a monthly or quarterly limit over a part period in different ways (by 30 days,
                                                     # by 30.4167, by the calendar month): the results lie within about this share of each other
PART_DAYS_NOTE = "the amounts only cover the data supplied"   # ends the warning about days with intervals missing
BLOCK_KEY = re.compile(r"(?P<charge>.+)\.block(?P<number>[1-9]\d*)")     # a printed block of a charge: general.block1, export.evening.block2


class QuantityError(ValueError):
    """The usage supplied does not contain what a charge needs."""


@dataclass(frozen=True)
class MonthPart:
    year: int
    month: int
    days: int                                        # days of the bill that fall in this calendar month
    days_in_month: int

    @property
    def label(self) -> str:
        return f"{self.year}-{self.month:02d}"

    @property
    def fraction(self) -> Decimal:
        return Decimal(self.days) / Decimal(self.days_in_month)


@dataclass(frozen=True)
class Period:
    start: date
    end: date
    days: int
    months: Tuple[MonthPart, ...]

    @property
    def month_count(self) -> Decimal:
        return sum((part.fraction for part in self.months), Decimal(0))

    @property
    def whole_months(self) -> bool:
        return all(part.days == part.days_in_month for part in self.months)


@dataclass(frozen=True)
class DemandPart:
    label: str                                       # a calendar month, or "period"
    billed: Decimal
    days: int
    months: Decimal


@dataclass(frozen=True)
class Measurement:
    period: Period
    registers: FrozenSet[str]
    energy: Mapping[int, Tuple[Decimal, ...]]        # position of the charge -> kWh per block (one value without blocks)
    demand: Mapping[int, Tuple[DemandPart, ...]]
    warnings: Tuple[str, ...]
    register_kwh: Mapping[str, float]                # metered kWh per register (empty for printed totals)
    used_keys: FrozenSet[str]                        # printed totals this tariff made use of


@dataclass(frozen=True)
class _Slot:
    day: date                                        # billing day: the date on the meter data as supplied
    month: int                                       # the rest is on the tariff's clock, for matching time windows
    minute: int
    weekday: bool
    workday: bool
    interval: Interval


def _decimal(value: float) -> Decimal:
    return Decimal(str(round(value, QUANTITY_PLACES)))


def period_between(start: date, end: date) -> Period:
    """The bill period from `start` to `end` (both included), split by calendar month."""
    if end < start:
        raise QuantityError("the end date is before the start date")
    counts: Dict[Tuple[int, int], int] = defaultdict(int)
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        counts[(day.year, day.month)] += 1
    months = tuple(MonthPart(year, month, days, calendar.monthrange(year, month)[1]) for (year, month), days in sorted(counts.items()))
    return Period(start=start, end=end, days=(end - start).days + 1, months=months)


def _slots(supplied: Sequence[Interval], on_clock: Sequence[Interval], holiday_dates: FrozenSet[date]) -> List[_Slot]:
    slots: List[_Slot] = []
    for original, shifted in zip(supplied, on_clock):
        clock_day = shifted.start.date()
        weekday = clock_day.weekday() < SATURDAY
        slots.append(_Slot(original.start.date(), clock_day.month, shifted.start.hour * 60 + shifted.start.minute, weekday,
                           weekday and clock_day not in holiday_dates, original))
    return slots


def _quarter_days(year: int, quarter: int) -> int:
    return sum(calendar.monthrange(year, quarter * MONTHS_PER_QUARTER + offset)[1] for offset in (1, 2, 3))


def block_shares(charge: Charge, period: Period) -> Dict[Any, float]:
    """Each block period the bill touches, with the share of it that the bill covers.

    Block periods are days, calendar months, calendar quarters, and years counted from the bill's first day.
    A limit is scaled by the share, so a bill for ten days of a month gets ten days' worth of a monthly limit.
    """
    if charge.block_period == "day":
        return {period.start + timedelta(days=offset): 1.0 for offset in range(period.days)}
    if charge.block_period == "month":
        return {(part.year, part.month): part.days / part.days_in_month for part in period.months}
    if charge.block_period == "quarter":
        covered: Dict[Tuple[int, int], int] = defaultdict(int)
        for part in period.months:
            covered[(part.year, (part.month - 1) // MONTHS_PER_QUARTER)] += part.days
        return {key: days / _quarter_days(*key) for key, days in covered.items()}
    years = (period.days - 1) // DAYS_PER_YEAR + 1
    return {index: min(DAYS_PER_YEAR, period.days - index * DAYS_PER_YEAR) / DAYS_PER_YEAR for index in range(years)}


def _block_key(charge: Charge, day: date, period: Period) -> Any:
    if charge.block_period == "day":
        return day
    if charge.block_period == "month":
        return (day.year, day.month)
    if charge.block_period == "quarter":
        return (day.year, (day.month - 1) // MONTHS_PER_QUARTER)
    return (day - period.start).days // DAYS_PER_YEAR


def _split(charge: Charge, quantity: float, share: float = 1.0) -> List[float]:
    """Spread a quantity over the charge's blocks, with every limit multiplied by `share`."""
    parts: List[float] = []
    lower = 0.0
    for block in charge.blocks:
        upper = float(block.upto) * share if block.upto is not None else math.inf
        parts.append(max(0.0, min(quantity, upper) - lower))
        lower = upper
    return parts


def _by_block(charge: Charge, per_key: Mapping[Any, float], period: Period, warnings: List[str]) -> Tuple[Decimal, ...]:
    if not charge.blocks:
        return (_decimal(sum(per_key.values())),)
    shares = block_shares(charge, period)
    totals = [0.0] * len(charge.blocks)
    for key, quantity in per_key.items():
        totals = [total + part for total, part in zip(totals, _split(charge, quantity, shares.get(key, 1.0)))]
    if any(shares.get(key, 1.0) < 1.0 for key in per_key):
        warnings.append(f"{charge.name}: block limits were scaled for the part of a {charge.block_period} that the bill covers")
    return tuple(_decimal(total) for total in totals)


def _member_for(tariff: Tariff, members: Sequence[int], slot: _Slot) -> int:
    rest: Optional[int] = None
    for position in members:
        charge = tariff.charges[position]
        if charge.otherwise:
            rest = position
        elif charge.applies(slot.month, slot.minute, slot.weekday, slot.workday):
            return position
    if rest is None:
        raise QuantityError(f"no charge covers {slot.day} {slot.minute // 60:02d}:{slot.minute % 60:02d}")
    return rest


def _energy(tariff: Tariff, slots: Sequence[_Slot], period: Period, warnings: List[str]) -> Tuple[Dict[int, Tuple[Decimal, ...]], Dict[str, float]]:
    always: Dict[str, List[int]] = defaultdict(list)
    groups: Dict[str, Dict[str, List[int]]] = defaultdict(lambda: defaultdict(list))
    for position, charge in enumerate(tariff.charges):
        if charge.kind == "energy" and charge.timed:
            groups[charge.register][charge.group].append(position)
        elif charge.kind == "energy":
            always[charge.register].append(position)
    totals: Dict[int, Dict[Any, float]] = defaultdict(lambda: defaultdict(float))
    registers: Dict[str, float] = defaultdict(float)
    for slot in slots:
        for register, kwh in slot.interval.kwh.items():
            registers[register] += kwh
            if not kwh:
                continue
            hit = list(always.get(register, ())) + [_member_for(tariff, members, slot) for members in groups.get(register, {}).values()]
            for position in hit:
                totals[position][_block_key(tariff.charges[position], slot.day, period)] += kwh
    energy = {p: _by_block(c, totals.get(p, {}), period, warnings) for p, c in enumerate(tariff.charges) if c.kind == "energy"}
    return energy, dict(registers)


def _average_demand(charge: Charge, members: Sequence[_Slot], power_factor: Optional[float]) -> float:
    hours = sum(slot.interval.minutes for slot in members) / 60.0
    kw = sum(slot.interval.kwh.get("general", 0.0) for slot in members) / hours
    if charge.unit == "kW":
        return kw
    if all(slot.interval.kva is not None for slot in members):
        return sum((slot.interval.kva or 0.0) * slot.interval.minutes for slot in members) / (hours * 60.0)
    if all(slot.interval.kvarh is not None for slot in members):
        return math.hypot(kw, sum(slot.interval.kvarh or 0.0 for slot in members) / hours)
    if power_factor:
        return kw / power_factor
    raise QuantityError(f"{charge.name}: a kVA demand charge needs kvarh or kVA in the interval data, or a power factor")


def _monthly_maximum(charge: Charge, slots: Sequence[_Slot], power_factor: Optional[float]) -> Dict[Tuple[int, int], float]:
    """Highest average demand over the charge's measuring interval, inside its time windows, for each billing month."""
    buckets: Dict[Tuple[date, int], List[_Slot]] = defaultdict(list)
    for slot in slots:
        buckets[(slot.day, slot.minute // charge.measure_minutes)].append(slot)
    highest: Dict[Tuple[int, int], float] = defaultdict(float)
    for (day, index), members in buckets.items():
        first = members[0]
        if charge.applies(first.month, index * charge.measure_minutes, first.weekday, first.workday):
            key = (day.year, day.month)
            highest[key] = max(highest[key], _average_demand(charge, members, power_factor))
    return highest


def _demand_parts(charge: Charge, highest: Mapping[Tuple[int, int], float], period: Period) -> Tuple[DemandPart, ...]:
    minimum = float(charge.minimum)
    if charge.reset == "bill_period":
        return (DemandPart("period", _decimal(max([minimum, *highest.values()])), period.days, period.month_count),)
    parts: List[DemandPart] = []
    for index, month in enumerate(period.months):
        span = period.months[max(0, index - ROLLING_MONTHS + 1): index + 1] if charge.reset == "rolling_12_months" else (month,)
        peak = max(highest.get((m.year, m.month), 0.0) for m in span)
        parts.append(DemandPart(month.label, _decimal(max(peak, minimum)), month.days, month.fraction))
    return tuple(parts)


def _demand(tariff: Tariff, slots: Sequence[_Slot], period: Period, power_factor: Optional[float], warnings: List[str]) -> Dict[int, Tuple[DemandPart, ...]]:
    result: Dict[int, Tuple[DemandPart, ...]] = {}
    finest = min(slot.interval.minutes for slot in slots)
    for position, charge in enumerate(tariff.charges):
        if charge.kind != "demand":
            continue
        result[position] = _demand_parts(charge, _monthly_maximum(charge, slots, power_factor), period)
        if finest > charge.measure_minutes:
            warnings.append(f"{charge.name}: demand is measured over {charge.measure_minutes} minutes but the data is {finest}-minute, so peaks may be understated")
        if charge.reset == "rolling_12_months":
            warnings.append(f"{charge.name}: the rolling 12 months maximum only reflects the data supplied; demand before {period.start} is unknown")
    return result


def _data_warnings(tariff: Tariff, usage: IntervalUsage, period: Period) -> List[str]:
    """Missing intervals, and time windows that do not line up with the metering intervals."""
    lengths = {interval.minutes for interval in usage.intervals}
    if len(lengths) != 1:
        return ["intervals of different lengths were supplied; no check for missing intervals was made"]
    length = lengths.pop()
    warnings: List[str] = []
    expected = minutes_between(usage, period.start, period.end) // length
    if len(usage.intervals) < expected:
        warnings.append(f"{expected - len(usage.intervals)} intervals are missing between {period.start} and {period.end}; {PART_DAYS_NOTE}")
    edges = {edge for charge in tariff.charges if charge.kind in ("energy", "demand") for when in charge.when for span in when.spans for edge in span}
    if any(edge % length for edge in edges):
        warnings.append(f"{tariff.id}: some of its time windows start or end inside a metering interval ({length}-minute data); "
                        "each interval's usage went to the window its start falls in")
    return warnings


def _need_hours(tariff: Tariff) -> None:
    """Usage can be placed in time only under a price list whose hours are all known."""
    unknown = tariff.unknown_hours()
    if unknown:
        raise QuantityError(f"the hours of {', '.join(unknown)} are not known (the source of this price list does not state them), so it can price printed "
                            "quantities only, not meter data or a forecast: establish the hours and write them into the record")


def measure_intervals(tariff: Tariff, usage: IntervalUsage, holiday_dates: FrozenSet[date], power_factor: Optional[float]) -> Measurement:
    if not usage.intervals:
        raise QuantityError("the usage holds no intervals")
    _need_hours(tariff)
    slots = _slots(usage.intervals, on_tariff_clock(usage, tariff.timezone, tariff.clock), holiday_dates)
    days = [slot.day for slot in slots]
    period = period_between(min(days), max(days))
    warnings = _data_warnings(tariff, usage, period)
    energy, register_kwh = _energy(tariff, slots, period, warnings)
    demand = _demand(tariff, slots, period, power_factor, warnings)
    return Measurement(period=period, registers=frozenset(register_kwh), energy=energy, demand=demand, warnings=tuple(warnings),
                       register_kwh=register_kwh, used_keys=frozenset())


def _timed_groups(tariff: Tariff, register: str) -> List[List[Charge]]:
    groups: Dict[str, List[Charge]] = defaultdict(list)
    for charge in tariff.charges:
        if charge.kind == "energy" and charge.timed and charge.register == register:
            groups[charge.group].append(charge)
    return list(groups.values())


def _summary_energy(tariff: Tariff, charge: Charge, quantities: Mapping[str, float]) -> Tuple[Optional[float], Set[str]]:
    """The printed quantity for one charge and the keys it came from; None when the totals do not give it."""
    key = charge.quantity_key()
    if key in quantities:
        return float(quantities[key]), {key}
    if charge.timed:
        return None, set()
    for members in _timed_groups(tariff, charge.register):
        keys = {member.quantity_key() for member in members}
        if keys <= set(quantities):
            return float(sum(quantities[name] for name in keys)), keys
    parts = {name for name in quantities if name.startswith(charge.register + ".") and not BLOCK_KEY.fullmatch(name)}
    if parts:
        return float(sum(quantities[name] for name in parts)), parts
    return None, set()


def _agreeing_totals(tariff: Tariff, quantities: Mapping[str, float]) -> Set[str]:
    """Register totals given beside a complete split: checked against it, and counted as used."""
    checked: Set[str] = set()
    for register in {charge.register for charge in tariff.charges if charge.kind == "energy"} & set(quantities):
        for members in _timed_groups(tariff, register):
            keys = {member.quantity_key() for member in members}
            if not keys <= set(quantities):
                continue
            total, parts = float(quantities[register]), float(sum(quantities[name] for name in keys))
            if abs(total - parts) > max(SPLIT_TOLERANCE_KWH, SPLIT_TOLERANCE_SHARE * total):
                raise QuantityError(f"the totals do not add up: {register} is {total:g} kWh but {', '.join(sorted(keys))} add up to {parts:g} kWh")
            checked.add(register)
    return checked


def block_key(key: str, number: int) -> str:
    """The name of one printed block of a charge, for usage given as printed totals."""
    return f"{key}.block{number}"


def _check_block_room(charge: Charge, parts: Sequence[float], period: Period) -> List[str]:
    """A printed block cannot hold more than its limit allows over the bill period.

    A limit per day is exact.  A limit per month, quarter or year has to be shared out when the bill covers part
    of one, and retailers do that in different ways: a block a little over this tool's share is kept as printed
    and noted; one well over it is refused.
    """
    share = sum(block_shares(charge, period).values())
    spread = 0.0 if charge.block_period == "day" else PRORATION_SPREAD
    notes: List[str] = []
    lower = 0.0
    for number, (block, quantity) in enumerate(zip(charge.blocks, parts), start=1):
        if block.upto is None:
            break
        room = (float(block.upto) - lower) * share
        over = quantity - room
        if over > max(SPLIT_TOLERANCE_KWH, SPLIT_TOLERANCE_SHARE * room, spread * room):
            raise QuantityError(f"{charge.name}: block {number} is given {quantity:g} kWh, but its limit allows at most {room:g} kWh over this period")
        if over > max(SPLIT_TOLERANCE_KWH, SPLIT_TOLERANCE_SHARE * room):
            notes.append(f"{charge.name}: block {number} is given {quantity:g} kWh, a little more than the {room:g} kWh that this tool's share of the limit "
                         f"per {charge.block_period} allows over this period; retailers share such a limit out in different ways, so the printed quantity was kept")
        lower = float(block.upto)
    return notes


def _printed_blocks(tariff: Tariff, quantities: Mapping[str, float], period: Period,
                    warnings: List[str]) -> Tuple[Dict[str, float], Dict[int, Tuple[float, ...]], Set[str]]:
    """Blocks printed on a bill, charge by charge.

    Returns the quantities with each such charge's blocks added up under the charge's own key, the blocks by
    position of the charge, and the block keys that were made use of.  A block that is not given counts as
    nothing: a bill does not print an empty block.
    """
    totals = dict(quantities)
    blocks: Dict[int, Tuple[float, ...]] = {}
    used: Set[str] = set()
    for position, charge in enumerate(tariff.charges):
        if charge.kind != "energy" or not charge.blocks:
            continue
        base = charge.quantity_key()
        given = {int(match.group("number")): float(value) for key, value in quantities.items()
                 for match in [BLOCK_KEY.fullmatch(key)] if match and match.group("charge") == base}
        if not given:
            continue
        if max(given) > len(charge.blocks):
            raise QuantityError(f"{charge.name} has {len(charge.blocks)} blocks, but a quantity was given for block {max(given)}")
        parts = tuple(given.get(number, 0.0) for number in range(1, len(charge.blocks) + 1))
        warnings.extend(_check_block_room(charge, parts, period))
        total = sum(parts)
        if base in quantities and abs(float(quantities[base]) - total) > max(SPLIT_TOLERANCE_KWH, SPLIT_TOLERANCE_SHARE * total):
            raise QuantityError(f"the totals do not add up: {base} is {float(quantities[base]):g} kWh but its blocks add up to {total:g} kWh")
        totals.setdefault(base, total)
        blocks[position] = parts
        used |= {block_key(base, number) for number in given} | ({base} if base in quantities else set())
    return totals, blocks, used


def _summary_registers(tariff: Tariff, quantities: Mapping[str, float]) -> FrozenSet[str]:
    named = {key.split(".")[0] for key in quantities}
    keyed = {charge.register for charge in tariff.charges if charge.kind == "energy" and charge.quantity_key() in quantities}
    return frozenset(named | keyed)


def measure_summary(tariff: Tariff, usage: SummaryUsage) -> Measurement:
    negative = sorted(key for key, value in usage.quantities.items() if value < 0)
    if negative:
        raise QuantityError("quantities cannot be negative: " + ", ".join(negative))
    period = period_between(usage.start, usage.end)
    warnings: List[str] = []
    quantities, printed_blocks, block_keys = _printed_blocks(tariff, usage.quantities, period, warnings)
    registers = _summary_registers(tariff, quantities)
    energy: Dict[int, Tuple[Decimal, ...]] = {}
    demand: Dict[int, Tuple[DemandPart, ...]] = {}
    missing: List[str] = []
    used: Set[str] = set(block_keys)
    for position, charge in enumerate(tariff.charges):
        if position in printed_blocks:
            energy[position] = tuple(_decimal(part) for part in printed_blocks[position])
        elif charge.kind == "energy" and charge.register in registers:
            value, keys = _summary_energy(tariff, charge, quantities)
            if value is None:
                missing.append(charge.quantity_key())
                continue
            used |= keys
            if charge.blocks:
                share = sum(block_shares(charge, period).values())
                energy[position] = tuple(_decimal(part) for part in _split(charge, value, share))
                key = charge.quantity_key()
                warnings.append(f"{charge.name}: block limits were scaled to the bill period and applied to its total, as if use were even; "
                                f"if the bill prints each block's kWh, give them as {block_key(key, 1)}, {block_key(key, 2)} instead")
            else:
                energy[position] = (_decimal(value),)
        elif charge.kind == "demand" and charge.quantity_key() in quantities:
            used.add(charge.quantity_key())
            billed = max(_decimal(float(quantities[charge.quantity_key()])), charge.minimum)
            demand[position] = (DemandPart("period", billed, period.days, period.month_count),)
        elif charge.kind == "demand":
            missing.append(charge.quantity_key())
    if missing:
        raise QuantityError("the usage totals do not give: " + ", ".join(sorted(set(missing))) + f" (given: {', '.join(sorted(quantities)) or 'nothing'})")
    used |= _agreeing_totals(tariff, quantities)
    return Measurement(period=period, registers=registers, energy=energy, demand=demand, warnings=tuple(warnings), register_kwh={}, used_keys=frozenset(used))


def measure(tariff: Tariff, usage: Usage, holiday_dates: Iterable[date] = (), power_factor: Optional[float] = None) -> Measurement:
    """Billable quantities for every charge of a tariff, from metered intervals or from printed totals."""
    if power_factor is not None and not 0 < power_factor <= 1:
        raise QuantityError(f"a power factor must be above 0 and at most 1, not {power_factor}")
    if isinstance(usage, SummaryUsage):
        return measure_summary(tariff, usage)
    return measure_intervals(tariff, usage, frozenset(holiday_dates), power_factor)


Slot = _Slot


def clock_slots(tariff: Tariff, usage: IntervalUsage, holiday_dates: Iterable[date] = ()) -> List[_Slot]:
    """Each interval with its billing day and its time on the tariff's clock, for callers that work interval by interval."""
    _need_hours(tariff)
    return _slots(usage.intervals, on_tariff_clock(usage, tariff.timezone, tariff.clock), frozenset(holiday_dates))


def charge_at(tariff: Tariff, members: Sequence[int], slot: _Slot) -> int:
    """Which of a group's time-limited charges applies in a slot (the position of the charge in the tariff)."""
    return _member_for(tariff, members, slot)
