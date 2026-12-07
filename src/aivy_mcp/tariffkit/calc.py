"""Bill arithmetic: apply one or more price lists to usage and show every line.

The result always carries where each price list came from and every warning raised on the way, so that an
answer built on it can say what it rests on.  Nothing is estimated silently: a tariff with parts that could
not be captured is refused unless the caller explicitly allows it, and usage that no charge prices is either
refused (a controlled load, a misspelt quantity) or reported (exports that earn nothing).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from .model import Charge, Tariff
from .quantities import BLOCK_KEY, Measurement, Period, QuantityError, measure
from .usage import IntervalUsage, SummaryUsage, Usage, UsageError

CENT = Decimal("0.01")
DAYS_PER_YEAR = Decimal(365)
MONTHS_PER_YEAR = Decimal(12)
HUNDRED = Decimal(100)
EXPORT = "export"
GENERAL = "general"
NO_CREDIT_NOTE = "earns no credit"                     # marks the warning about exports no price list pays for


class BillError(ValueError):
    """A bill cannot be worked out from what was given; the message says what is missing or unsupported."""


@dataclass(frozen=True)
class Holidays:
    """Public holidays of one region, and the dates the list is known to be complete for."""

    dates: FrozenSet[date] = frozenset()
    covered_from: Optional[date] = None
    covered_to: Optional[date] = None

    def covers(self, start: date, end: date) -> bool:
        return self.covered_from is not None and self.covered_to is not None and self.covered_from <= start and end <= self.covered_to


@dataclass(frozen=True)
class Line:
    tariff_id: str
    kind: str
    name: str
    quantity: Decimal
    unit: str
    rate: Decimal
    rate_unit: str
    amount: Decimal                                  # as the price list states it (with or without tax); negative for credits
    taxable: bool
    tax_included: bool
    tax_rate: Decimal
    note: str = ""
    discountable: bool = True


@dataclass(frozen=True)
class Bill:
    start: date
    end: date
    days: int
    currency: str
    tax_name: str
    usage_label: str
    tariffs: Tuple[Tariff, ...]
    lines: Tuple[Line, ...]
    conditional: Tuple[Line, ...]                    # discounts that depend on a condition: shown, never applied
    total_ex_tax: Decimal
    tax: Decimal
    total_inc_tax: Decimal
    warnings: Tuple[str, ...]
    unpriced: Mapping[str, Decimal]                  # usage no charge prices, by register (exports without a feed-in rate)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "period": {"start": self.start.isoformat(), "end": self.end.isoformat(), "days": self.days},
            "currency": self.currency, "usage": self.usage_label,
            "tariffs": [_tariff_dict(tariff) for tariff in self.tariffs],
            "lines": [line_dict(line) for line in self.lines],
            "conditional_discounts_not_applied": [line_dict(line) for line in self.conditional],
            "total_ex_tax": str(self.total_ex_tax), "tax_name": self.tax_name, "tax": str(self.tax), "total_inc_tax": str(self.total_inc_tax),
            "usage_not_priced_kwh": {register: plain(quantity) for register, quantity in self.unpriced.items()},
            "warnings": list(self.warnings),
        }


def money(value: Decimal) -> Decimal:
    """An amount to the cent, halves rounded up: the one rounding used everywhere a figure is shown."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def plain(value: Decimal) -> str:
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def line_dict(line: Line) -> Dict[str, Any]:
    return {"tariff_id": line.tariff_id, "kind": line.kind, "name": line.name, "quantity": plain(line.quantity), "unit": line.unit,
            "rate": plain(line.rate), "rate_unit": line.rate_unit, "amount": str(money(line.amount) or CENT * 0),
            "amount_includes_tax": line.tax_included if line.taxable else None, "note": line.note}


def _tariff_dict(tariff: Tariff) -> Dict[str, Any]:
    return {"id": tariff.id, "name": tariff.name, "provider": tariff.provider, "kind": tariff.kind, "distributor": tariff.distributor,
            "valid_from": tariff.valid_from.isoformat(), "valid_to": tariff.valid_to.isoformat() if tariff.valid_to else None,
            "prices_include_tax": tariff.prices_include_tax, "source": dict(tariff.source), "notes": list(tariff.notes)}


def _line(tariff: Tariff, charge: Charge, quantity: Decimal, unit: str, rate: Decimal, rate_unit: str, amount: Decimal, name: str = "", note: str = "") -> Line:
    included = tariff.prices_include_tax if charge.tax_included is None else charge.tax_included
    return Line(tariff_id=tariff.id, kind=charge.kind, name=name or charge.name, quantity=quantity, unit=unit, rate=rate, rate_unit=rate_unit,
                amount=amount * charge.multiplier, taxable=charge.taxable, tax_included=included, tax_rate=tariff.tax_rate, note=note,
                discountable=charge.discountable)


def _fixed_line(tariff: Tariff, charge: Charge, period: Period) -> Line:
    if charge.per == "day":
        quantity, unit = Decimal(period.days), "days"
    elif charge.per == "month":
        quantity, unit = period.month_count, "months"
    elif period.whole_months:
        quantity, unit = period.month_count / MONTHS_PER_YEAR, "years"          # twelve whole months are one year, leap year or not
    else:
        quantity, unit = Decimal(period.days) / DAYS_PER_YEAR, "years"
    return _line(tariff, charge, quantity, unit, charge.rate, f"{tariff.currency}/{charge.per}", charge.rate * quantity)


def block_name(charge_name: str, number: int) -> str:
    """The name of the line for one block of a stepped charge."""
    return f"{charge_name}, block {number}"


def _energy_lines(tariff: Tariff, charge: Charge, quantities: Sequence[Decimal]) -> List[Line]:
    sign = Decimal(-1) if charge.credit else Decimal(1)
    unit = f"{tariff.currency}/kWh"
    if not charge.blocks:
        return [_line(tariff, charge, quantities[0], "kWh", charge.rate, unit, sign * quantities[0] * charge.rate)]
    lines: List[Line] = []
    lower: Optional[Decimal] = None
    for number, (block, quantity) in enumerate(zip(charge.blocks, quantities), start=1):
        span = f"above {plain(lower)}" if block.upto is None and lower is not None else f"up to {plain(block.upto)}" if block.upto is not None else "all"
        lines.append(_line(tariff, charge, quantity, "kWh", block.rate, unit, sign * quantity * block.rate, name=block_name(charge.name, number),
                           note=f"{span} kWh per {charge.block_period}"))
        lower = block.upto
    return lines


def _demand_line(tariff: Tariff, charge: Charge, measured: Measurement, position: int) -> Line:
    parts = measured.demand[position]
    amount = sum((part.billed * charge.rate * (part.months if charge.per == "month" else Decimal(part.days)) for part in parts), Decimal(0))
    note = "; ".join(f"{part.label}: {plain(part.billed)} {charge.unit}" for part in parts) if len(parts) > 1 else ""
    return _line(tariff, charge, max(part.billed for part in parts), charge.unit, charge.rate, f"{tariff.currency}/{charge.unit}/{charge.per}", amount, note=note)


def _priced(tariff: Tariff, measured: Measurement) -> List[Line]:
    lines: List[Line] = []
    for position, charge in enumerate(tariff.charges):
        if charge.kind == "fixed" and (not charge.requires_register or charge.requires_register in measured.registers):
            lines.append(_fixed_line(tariff, charge, measured.period))
        elif charge.kind == "energy" and charge.register in measured.registers and position in measured.energy:
            lines.extend(_energy_lines(tariff, charge, measured.energy[position]))
        elif charge.kind == "demand" and position in measured.demand:
            lines.append(_demand_line(tariff, charge, measured, position))
    return lines


def _on_tariff_basis(line: Line, tariff: Tariff) -> Decimal:
    """A line's amount stated the way the tariff states its prices (with or without tax)."""
    if not line.taxable or line.tax_included == tariff.prices_include_tax:
        return line.amount
    gross_up = Decimal(1) + tariff.tax_rate
    return line.amount * gross_up if tariff.prices_include_tax else line.amount / gross_up


def _discounts(tariff: Tariff, priced: Sequence[Line]) -> Tuple[List[Line], List[Line]]:
    """Guaranteed discounts (applied) and conditional ones (worked out on the discounted bill, but only shown).

    A discount is a share of the charges it covers, all taken on the tariff's own tax basis; charges marked as
    not discountable (membership fees) and credits are left out of the base.
    """
    eligible = [line for line in priced if line.discountable and line.amount > 0]
    usage_base = sum((_on_tariff_basis(line, tariff) for line in eligible if line.kind == "energy"), Decimal(0))
    bill_base = sum((_on_tariff_basis(line, tariff) for line in eligible), Decimal(0))
    applied: List[Line] = []
    offered: List[Line] = []
    for charge in sorted((c for c in tariff.charges if c.kind == "discount"), key=lambda c: bool(c.condition)):
        base = usage_base if charge.applies_to == "usage" else bill_base + sum((line.amount for line in applied), Decimal(0))
        share = charge.percent / HUNDRED
        line = _line(tariff, charge, base, tariff.currency, share, f"share of the {charge.applies_to}", -base * share, note=charge.condition)
        (offered if charge.condition else applied).append(line)
    return applied, offered


def _totals(lines: Sequence[Line]) -> Tuple[Decimal, Decimal, Decimal]:
    before = after = Decimal(0)
    for line in lines:
        gross_up = Decimal(1) + line.tax_rate
        if not line.taxable:
            before, after = before + line.amount, after + line.amount
        elif line.tax_included:
            before, after = before + line.amount / gross_up, after + line.amount
        else:
            before, after = before + line.amount, after + line.amount * gross_up
    return money(before), money(after) - money(before), money(after)


def _warnings(tariff: Tariff, period: Period, holidays: Holidays, usage: Usage, allow_unmodelled: bool) -> List[str]:
    notes: List[str] = [f"{tariff.id}: not modelled: {text}" for text in tariff.unmodelled] if allow_unmodelled else []
    notes.extend(tariff.caveats)
    before, after = period.start < tariff.valid_from, tariff.valid_to is not None and period.end > tariff.valid_to
    apart = period.end < tariff.valid_from or (tariff.valid_to is not None and period.start > tariff.valid_to)
    typical = isinstance(usage, IntervalUsage) and usage.synthetic
    if apart or ((before or after) and not typical):
        notes.append(f"{tariff.id}: the usage dates ({period.start} to {period.end}) fall outside the dates this price list is valid for "
                     f"({tariff.valid_from} to {tariff.valid_to or 'open'})")
    elif before or after:
        notes.append("the amounts apply the prices in force now to a whole year of typical usage; prices can change during the year")
    if isinstance(usage, IntervalUsage) and tariff.uses_working_days() and not holidays.covers(period.start, period.end):
        notes.append(f"{tariff.id}: no public holiday list for {tariff.holidays} covers {period.start} to {period.end}; "
                     "every Monday to Friday was treated as a working day")
    return notes


def _usage_label(usage: Usage) -> Tuple[str, List[str]]:
    if isinstance(usage, SummaryUsage):
        return usage.label or "totals as printed on a bill", []
    if usage.synthetic:
        return usage.label or "typical daily pattern", [f"usage is a typical pattern ({usage.label or 'no label'}), not this customer's metered data"]
    return usage.label or "metered intervals", []


def _unpriced(tariffs: Sequence[Tariff], usage: Usage, measurements: Sequence[Measurement], warnings: List[str]) -> Dict[str, Decimal]:
    """Usage that no charge of any of the price lists prices.

    Exports without a feed-in rate are reported: they simply earn nothing.  So is general usage under a price
    list that has no usage rate at all (a demand-only network tariff).  Anything else is refused, because a bill
    that leaves out part of the customer's consumption (a controlled load, a misspelt quantity, a printed split
    or block that no charge takes) is wrong.
    """
    names = ", ".join(tariff.id for tariff in tariffs)
    if isinstance(usage, SummaryUsage):
        used: Set[str] = set().union(*(measured.used_keys for measured in measurements))
        left = {key: Decimal(str(value)) for key, value in usage.quantities.items() if key not in used}
        known = sorted({charge.quantity_key() for tariff in tariffs for charge in tariff.charges if charge.kind in ("energy", "demand")})
        template = "these quantities are not used by any charge of {names}: {keys}. Quantities it does use: " + ", ".join(known)
    else:
        priced = {charge.register for tariff in tariffs for charge in tariff.charges if charge.kind == "energy"}
        left = {register: Decimal(str(round(kwh, 6))) for register, kwh in measurements[0].register_kwh.items() if kwh > 0 and register not in priced}
        template = "the usage has kWh that {names} does not price, on: {keys}. A bill that left it out would be too low"
    rated = isinstance(usage, SummaryUsage) and any(charge.kind == "energy" and charge.register == GENERAL for tariff in tariffs for charge in tariff.charges)
    refused = sorted(key for key in left if key.split(".")[0] not in (EXPORT, GENERAL) or (key.split(".")[0] == GENERAL and (rated or BLOCK_KEY.fullmatch(key))))
    if refused:
        raise BillError(template.format(names=names, keys=", ".join(refused)))
    for key, quantity in left.items():
        if quantity > 0 and key.split(".")[0] == EXPORT:
            warnings.append(f"{plain(quantity)} kWh of {key} {NO_CREDIT_NOTE}: {names} has no feed-in rate for it")
        elif quantity > 0:
            warnings.append(f"{plain(quantity)} kWh of general usage is not charged per kWh: {names} has no usage rate (only fixed or demand charges)")
    return {key: quantity for key, quantity in left.items() if quantity > 0}


def calculate(tariffs: Sequence[Tariff], usage: Usage, holidays: Optional[Mapping[str, Holidays]] = None,
              power_factor: Optional[float] = None, allow_unmodelled: bool = False) -> Bill:
    """The bill for `usage` under `tariffs` (several price lists stack, e.g. a retail contract plus a network tariff)."""
    if not tariffs:
        raise BillError("no price list was given")
    label, warnings = _usage_label(usage)
    lines: List[Line] = []
    conditional: List[Line] = []
    measurements: List[Measurement] = []
    for tariff in tariffs:
        if tariff.unmodelled and not allow_unmodelled:
            raise BillError(f"{tariff.id}: parts of this price list are not modelled, so no bill is given: " + "; ".join(tariff.unmodelled))
        calendar = (holidays or {}).get(tariff.holidays, Holidays())
        try:
            measured = measure(tariff, usage, calendar.dates, power_factor)
        except (QuantityError, UsageError) as error:
            raise BillError(f"{tariff.id}: {error}") from error
        measurements.append(measured)
        priced = _priced(tariff, measured)
        applied, offered = _discounts(tariff, priced)
        lines.extend(priced + applied)
        conditional.extend(offered)
        warnings.extend(list(measured.warnings) + _warnings(tariff, measured.period, calendar, usage, allow_unmodelled))
    unpriced = _unpriced(tariffs, usage, measurements, warnings)
    period = measurements[0].period
    before, tax, after = _totals(lines)
    first = tariffs[0]
    return Bill(start=period.start, end=period.end, days=period.days, currency=first.currency, tax_name=first.tax_name, usage_label=label,
                tariffs=tuple(tariffs), lines=tuple(lines), conditional=tuple(conditional), total_ex_tax=before, tax=tax, total_inc_tax=after,
                warnings=tuple(dict.fromkeys(warnings)), unpriced=unpriced)


def with_rounded_total(bill: Bill, places: str = "1") -> Decimal:
    """The total including tax rounded to whole currency units (how regulators state annual reference prices)."""
    return bill.total_inc_tax.quantize(Decimal(places), rounding=ROUND_HALF_UP)


__all__ = ["Bill", "BillError", "Holidays", "Line", "block_name", "calculate", "line_dict", "money", "plain", "with_rounded_total"]
