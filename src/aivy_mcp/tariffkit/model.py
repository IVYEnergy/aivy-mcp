"""Tariff records: the shape of one price list in the tables, and the checks every record must pass.

A record is a plain JSON object (described in references/data-format.md).  `tariff_from_dict` turns it into
frozen dataclasses and refuses anything that cannot be read with certainty: time windows that overlap or leave
gaps, missing sources, bad dates.  Refusing is the point - a price list that is ambiguous must not produce a bill.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

MINUTES_PER_DAY = 1440
DAY_TYPES = ("all", "weekday", "weekend", "workday", "non_workday")
HOLIDAY_DAY_TYPES = ("workday", "non_workday")
KINDS = ("regulated", "retail_plan", "network", "contract")
CUSTOMER_CLASSES = ("residential", "small_business", "ci")
CHARGE_KINDS = ("fixed", "energy", "demand", "discount")
FIXED_PER = ("day", "month", "year")
DEMAND_PER = ("day", "month")
DEMAND_UNITS = ("kW", "kVA")
DEMAND_RESET = ("month", "rolling_12_months", "bill_period")
BLOCK_PERIODS = ("day", "month", "quarter", "year")
DISCOUNT_BASES = ("usage", "bill")
DAY_SITUATIONS = ((True, True), (True, False), (False, False))   # (weekday, workday): working weekday, weekday holiday, weekend
REQUIRED = ("id", "market", "jurisdiction", "kind", "customer_class", "name", "provider", "valid_from", "timezone", "currency", "charges", "source", "tax")
SOURCE_REQUIRED = ("title", "retrieved")
FIXED_OFFSET = re.compile(r"[+-]\d{2}:\d{2}")
CLOCK_TIME = re.compile(r"(\d{1,2}):(\d{2})")
MAX_PROBLEMS_PER_REGISTER = 3


class TariffError(ValueError):
    """A tariff record is malformed.  Carries every problem found, not only the first."""

    def __init__(self, tariff_id: str, problems: Sequence[str]) -> None:
        self.tariff_id = tariff_id
        self.problems = tuple(problems)
        super().__init__(f"{tariff_id}: " + "; ".join(problems))


@dataclass(frozen=True)
class When:
    """One condition on time: kind of day, time spans within the day, months.  Empty spans or months mean 'any'."""

    days: str = "all"
    spans: Tuple[Tuple[int, int], ...] = ()          # minutes from midnight, start included, end excluded
    months: Tuple[int, ...] = ()

    def matches(self, month: int, minute: int, weekday: bool, workday: bool) -> bool:
        if self.months and month not in self.months:
            return False
        if not _day_matches(self.days, weekday, workday):
            return False
        return not self.spans or any(start <= minute < end for start, end in self.spans)


@dataclass(frozen=True)
class Block:
    upto: Optional[Decimal]                          # cumulative kWh within the block period; None on the last block
    rate: Decimal


@dataclass(frozen=True)
class Charge:
    kind: str                                        # fixed | energy | demand | discount
    name: str
    rate: Decimal = Decimal(0)
    per: str = ""                                    # fixed: day | month | year.  demand: day | month
    register: str = "general"                        # energy: general | export | controlled_load_1 | ...
    period: str = ""                                 # energy: label of its time period (peak, offpeak, ...)
    group: str = ""                                  # energy: charges sharing a register and group are alternatives by time
    when: Tuple[When, ...] = ()
    otherwise: bool = False                          # energy: takes whatever its group's time windows leave
    hours_unknown: bool = False                      # energy, demand: limited to hours its source does not state (a bill prints rates, not hours)
    blocks: Tuple[Block, ...] = ()
    block_period: str = ""
    multiplier: Decimal = Decimal(1)
    credit: bool = False                             # the amount is paid to the customer (feed-in)
    taxable: bool = True
    tax_included: Optional[bool] = None              # overrides the tariff's setting for this charge
    requires_register: str = ""                      # fixed: only when the customer has this register
    unit: str = ""                                   # demand: kW | kVA
    measure_minutes: int = 30
    reset: str = "month"
    minimum: Decimal = Decimal(0)
    percent: Decimal = Decimal(0)                    # discount
    applies_to: str = ""                             # discount: usage | bill
    condition: str = ""                              # discount: empty when guaranteed
    discountable: bool = True                        # false for charges a bill discount does not reach (membership fees)
    key: str = ""                                    # name of this quantity when usage is given as printed totals

    def applies(self, month: int, minute: int, weekday: bool, workday: bool) -> bool:
        """Whether this charge's own time windows include the moment (always true without windows)."""
        return not self.when or any(w.matches(month, minute, weekday, workday) for w in self.when)

    @property
    def timed(self) -> bool:
        return bool(self.when) or self.otherwise or self.hours_unknown

    def quantity_key(self) -> str:
        if self.key:
            return self.key
        if self.kind == "demand":
            return "demand." + (self.period or re.sub(r"[^a-z0-9]+", "_", self.name.lower()).strip("_"))
        return f"{self.register}.{self.period}" if self.timed else self.register


@dataclass(frozen=True)
class Tariff:
    id: str
    market: str
    jurisdiction: str
    distributor: str
    kind: str
    customer_class: str
    name: str
    provider: str
    valid_from: date
    valid_to: Optional[date]
    timezone: str
    clock: str                                       # local (with daylight saving) | standard | a fixed offset such as +10:00
    tax_name: str
    tax_rate: Decimal
    prices_include_tax: bool
    currency: str
    holidays: str                                    # key of the public holiday list, e.g. AU-NSW
    charges: Tuple[Charge, ...]
    source: Mapping[str, str]
    notes: Tuple[str, ...] = ()                      # conditions and terms a reader should see
    caveats: Tuple[str, ...] = ()                    # known gaps that do not stop a calculation
    unmodelled: Tuple[str, ...] = ()                 # parts of the price list not captured: a calculation is refused
    extra: Mapping[str, Any] = field(default_factory=dict)

    def uses_working_days(self) -> bool:
        return any(w.days in HOLIDAY_DAY_TYPES for charge in self.charges for w in charge.when)

    def valid_on(self, day: date) -> bool:
        return self.valid_from <= day and (self.valid_to is None or day <= self.valid_to)

    def depends_on_time_of_day(self) -> bool:
        """Whether the bill changes with when electricity is used, not only with how much."""
        return any(charge.kind == "demand" or charge.hours_unknown or (charge.kind == "energy" and charge.timed and any(w.spans for w in charge.when))
                   for charge in self.charges)

    def unknown_hours(self) -> Tuple[str, ...]:
        """Names of the charges limited to hours that are not known: usage cannot be placed in time under this price list."""
        return tuple(charge.name for charge in self.charges if charge.hours_unknown)


def _day_matches(days: str, weekday: bool, workday: bool) -> bool:
    if days == "all":
        return True
    if days == "weekday":
        return weekday
    if days == "weekend":
        return not weekday
    if days == "workday":
        return workday
    return not workday


def _minutes(text: Any) -> int:
    match = CLOCK_TIME.fullmatch(str(text).strip())
    minutes = int(match.group(1)) * 60 + int(match.group(2)) if match else -1
    if not 0 <= minutes <= MINUTES_PER_DAY:
        raise ValueError(f"not a time of day: {text!r}")
    return minutes


def _spans(times: Any) -> Tuple[Tuple[int, int], ...]:
    """Time windows as minute spans; a window that passes midnight becomes two spans on the same calendar day."""
    spans: List[Tuple[int, int]] = []
    for pair in times or ():
        start, end = _minutes(pair[0]), _minutes(pair[1])
        end = MINUTES_PER_DAY if end == 0 else end
        if start == end:
            raise ValueError(f"empty time window {list(pair)!r}; leave 'times' out for the whole day")
        spans.extend([(start, end)] if start < end else [(0, end), (start, MINUTES_PER_DAY)])
    return tuple(sorted(spans))


def _when(raw: Mapping[str, Any]) -> When:
    days = raw.get("days", "all")
    months = tuple(int(month) for month in raw.get("months") or ())
    if days not in DAY_TYPES:
        raise ValueError(f"days must be one of {DAY_TYPES}, not {days!r}")
    if any(not 1 <= month <= 12 for month in months):
        raise ValueError(f"months must be 1 to 12: {list(months)!r}")
    return When(days=days, spans=_spans(raw.get("times")), months=months)


def _number(value: Any) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError(f"not a number: {value!r}")
    try:
        return Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"not a number: {value!r}") from error


def _blocks(raw: Any) -> Tuple[Block, ...]:
    blocks = tuple(Block(upto=None if b.get("upto") is None else _number(b["upto"]), rate=_number(b.get("rate"))) for b in raw or ())
    if not blocks:
        return ()
    limits = [block.upto for block in blocks[:-1]]
    if blocks[-1].upto is not None or any(limit is None for limit in limits) or limits != sorted(set(limits)):          # type: ignore[type-var]
        raise ValueError("block limits must rise and the last block must have no limit")
    return blocks


def _flag(raw: Mapping[str, Any], key: str, default: Optional[bool]) -> Optional[bool]:
    """A yes/no setting, which must be a real true or false ("false" as text would otherwise count as yes)."""
    value = raw.get(key, default)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"'{key}' must be true or false, not {value!r}")
    return value


def _multiplier(raw: Mapping[str, Any], factors: Mapping[str, Decimal]) -> Decimal:
    result = _number(raw.get("multiplier", 1))
    for name in raw.get("multiply_by") or ():
        if name not in factors:
            raise ValueError(f"factor {name!r} is not defined under 'factors'")
        result *= factors[name]
    return result


def _check_hours(charge: Charge) -> None:
    if charge.hours_unknown and charge.kind not in ("energy", "demand"):
        raise ValueError("only a usage or demand charge can have hours that are not known")
    if charge.hours_unknown and (charge.when or charge.otherwise):
        raise ValueError("'hours_unknown' cannot be combined with time windows or 'otherwise': either the hours are known or they are not")


def _check_charge(charge: Charge) -> None:
    if charge.credit and charge.kind != "energy":
        raise ValueError("only an energy charge can be a credit to the customer")
    _check_hours(charge)
    if charge.kind == "fixed" and charge.per not in FIXED_PER:
        raise ValueError(f"a fixed charge is per {FIXED_PER}")
    if charge.kind == "energy" and charge.blocks and charge.block_period not in BLOCK_PERIODS:
        raise ValueError(f"block_period must be one of {BLOCK_PERIODS}")
    if charge.kind == "energy" and charge.otherwise and charge.when:
        raise ValueError("'otherwise' cannot be combined with time windows")
    if charge.kind == "energy" and charge.timed and not charge.period and not charge.key:
        raise ValueError("a charge limited by time needs a 'period' label")
    if charge.kind == "demand" and (charge.unit not in DEMAND_UNITS or charge.per not in DEMAND_PER or charge.reset not in DEMAND_RESET):
        raise ValueError(f"a demand charge needs unit {DEMAND_UNITS}, per {DEMAND_PER} and reset {DEMAND_RESET}")
    if charge.kind == "demand" and charge.measure_minutes not in (5, 15, 30, 60):
        raise ValueError("measure_minutes must be 5, 15, 30 or 60")
    if charge.kind == "discount" and (charge.applies_to not in DISCOUNT_BASES or charge.percent <= 0):
        raise ValueError(f"a discount needs a percent above zero and applies_to from {DISCOUNT_BASES}")
    if charge.rate < 0 or any(block.rate < 0 for block in charge.blocks):
        raise ValueError("rates cannot be negative; use 'credit' for amounts paid to the customer")


def _charge(raw: Mapping[str, Any], factors: Mapping[str, Decimal]) -> Charge:
    kind, name = raw.get("kind"), str(raw.get("name") or "")
    if kind not in CHARGE_KINDS or not name:
        raise ValueError(f"needs a name and a kind from {CHARGE_KINDS}")
    charge = Charge(
        kind=kind, name=name, rate=_number(raw.get("rate", 0)), per=str(raw.get("per", "")), register=str(raw.get("register", "general")),
        period=str(raw.get("period", "")), group=str(raw.get("group", "")), when=tuple(_when(w) for w in raw.get("when") or ()),
        otherwise=bool(_flag(raw, "otherwise", False)), hours_unknown=bool(_flag(raw, "hours_unknown", False)),
        blocks=_blocks(raw.get("blocks")), block_period=str(raw.get("block_period", "")),
        multiplier=_multiplier(raw, factors), credit=bool(_flag(raw, "credit", False)), taxable=bool(_flag(raw, "taxable", True)),
        tax_included=_flag(raw, "tax_included", None), discountable=bool(_flag(raw, "discountable", True)),
        requires_register=str(raw.get("requires_register", "")), unit=str(raw.get("unit", "")),
        measure_minutes=int(raw.get("measure_minutes", 30)), reset=str(raw.get("reset", "month")), minimum=_number(raw.get("minimum", 0)),
        percent=_number(raw.get("percent", 0)), applies_to=str(raw.get("applies_to", "")), condition=str(raw.get("condition", "")),
        key=str(raw.get("key", "")),
    )
    _check_charge(charge)
    return charge


def _charges(record: Mapping[str, Any], problems: List[str]) -> Tuple[Charge, ...]:
    factors: Dict[str, Decimal] = {}
    for name, value in (record.get("factors") or {}).items():
        try:
            factors[name] = _number(value)
        except ValueError as error:
            problems.append(f"factor {name}: {error}")
    charges: List[Charge] = []
    for raw in record.get("charges") or ():
        try:
            charges.append(_charge(raw, factors))
        except (ValueError, TypeError, KeyError, IndexError) as error:
            problems.append(f"charge {raw.get('name', '(unnamed)') if isinstance(raw, Mapping) else raw!r}: {error}")
    if not charges and not problems:
        problems.append("charges: at least one charge is needed")
    return tuple(charges)


def _group_problems(label: str, charges: Sequence[Charge]) -> List[str]:
    """Every moment of the year must fall under exactly one of a group's time-limited charges."""
    rest = [charge for charge in charges if charge.otherwise]
    windowed = [charge for charge in charges if charge.when]
    if len(rest) > 1:
        return [f"{label}: more than one 'otherwise' charge"]
    cuts = sorted({0, MINUTES_PER_DAY, *(edge for charge in windowed for w in charge.when for span in w.spans for edge in span)})
    problems: List[str] = []
    for month in range(1, 13):
        for weekday, workday in DAY_SITUATIONS:
            for minute in cuts[:-1]:
                hits = [charge.name for charge in windowed if charge.applies(month, minute, weekday, workday)]
                moment = f"month {month}, {'working day' if workday else 'weekday holiday' if weekday else 'weekend'}, {minute // 60:02d}:{minute % 60:02d}"
                if len(hits) > 1:
                    problems.append(f"{label}: more than one charge applies at {moment} ({', '.join(hits)})")
                elif not hits and not rest:
                    problems.append(f"{label}: no charge applies at {moment}")
                if len(problems) >= MAX_PROBLEMS_PER_REGISTER:
                    return problems
    return problems


def _coverage_problems(charges: Sequence[Charge]) -> List[str]:
    groups: Dict[Tuple[str, str], List[Charge]] = {}
    for charge in charges:
        if charge.kind == "energy" and charge.timed:
            groups.setdefault((charge.register, charge.group), []).append(charge)
    problems: List[str] = []
    for (register, group), members in sorted(groups.items()):
        if not any(member.hours_unknown for member in members):          # hours that are not known cannot be checked for gaps and overlaps
            problems.extend(_group_problems(f"{register}{'/' + group if group else ''}", members))
    return problems


def _header_problems(record: Mapping[str, Any]) -> List[str]:
    problems = [f"{key}: missing" for key in REQUIRED if record.get(key) in (None, "", [], {})]
    if record.get("kind") not in KINDS:
        problems.append(f"kind: must be one of {KINDS}")
    if record.get("customer_class") not in CUSTOMER_CLASSES:
        problems.append(f"customer_class: must be one of {CUSTOMER_CLASSES}")
    clock = record.get("clock", "local")
    if clock not in ("local", "standard") and not FIXED_OFFSET.fullmatch(str(clock)):
        problems.append("clock: must be local, standard or a fixed offset such as +10:00")
    source = record.get("source") or {}
    missing = [key for key in SOURCE_REQUIRED if not source.get(key)]
    if missing or not (source.get("url") or source.get("publisher")):
        problems.append("source: needs a title, a retrieval date and a url or publisher")
    return problems


def _date(record: Mapping[str, Any], key: str, problems: List[str], required: bool) -> Optional[date]:
    value = record.get(key)
    if value in (None, "") and not required:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        problems.append(f"{key}: not a date ({value!r})")
        return None


def _tax(record: Mapping[str, Any], problems: List[str]) -> Tuple[str, Decimal, bool]:
    tax = record.get("tax") or {}
    try:
        rate = _number(tax.get("rate"))
    except ValueError:
        rate = Decimal(0)
        problems.append("tax: needs a name, a rate and whether prices include it")
    if tax and not isinstance(tax.get("included"), bool):
        problems.append("tax: 'included' must be true or false")
    return str(tax.get("name", "")), rate, bool(tax.get("included", False))


def tariff_from_dict(record: Mapping[str, Any]) -> Tariff:
    """Read one tariff record, or raise TariffError listing everything wrong with it."""
    tariff_id = str(record.get("id") or "(no id)")
    problems = _header_problems(record)
    start = _date(record, "valid_from", problems, required=True)
    end = _date(record, "valid_to", problems, required=False)
    if start and end and end < start:
        problems.append("valid_to: earlier than valid_from")
    tax_name, tax_rate, tax_included = _tax(record, problems)
    charges = _charges(record, problems)
    problems.extend(_coverage_problems(charges))
    holidays = str(record.get("holidays", ""))
    if not holidays and any(w.days in HOLIDAY_DAY_TYPES for charge in charges for w in charge.when):
        problems.append("holidays: a tariff with working-day windows must name its public holiday list")
    if problems or start is None:
        raise TariffError(tariff_id, problems)
    return Tariff(
        id=tariff_id, market=str(record["market"]), jurisdiction=str(record["jurisdiction"]), distributor=str(record.get("distributor", "")),
        kind=str(record["kind"]), customer_class=str(record["customer_class"]), name=str(record["name"]), provider=str(record["provider"]),
        valid_from=start, valid_to=end, timezone=str(record["timezone"]), clock=str(record.get("clock", "local")), tax_name=tax_name,
        tax_rate=tax_rate, prices_include_tax=tax_included, currency=str(record["currency"]), holidays=holidays, charges=charges,
        source=dict(record["source"]), notes=tuple(record.get("notes") or ()), caveats=tuple(record.get("caveats") or ()),
        unmodelled=tuple(record.get("unmodelled") or ()), extra=dict(record.get("extra") or {}),
    )
