"""A price list as a planner needs it: what one more kWh costs in each interval, and what a higher peak costs.

The planner minimises a bill, so its objective must be the bill.  This module reads the same tariff records as
the bill calculator and turns them into three things for a run of intervals:

- an import price and an export price per interval (everything charged or credited per kWh, with loss factors,
  tax and guaranteed discounts included);
- block terms, for charges whose rate depends on how much has been used that day (a free period with a cap);
- demand terms: which intervals are measured together, and what one more kW or kVA of peak costs over all the
  months it will be billed for.

The plan a planner produces from these is then priced again by the bill calculator itself; the two must agree.
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .calc import Holidays
from .model import Charge, Tariff
from .quantities import Slot, charge_at, clock_slots
from .usage import IntervalUsage

GENERAL, EXPORT = "general", "export"
ROLLING_MONTHS = 12
DAYS_PER_MONTH = 365.0 / 12.0
HUNDRED = 100.0


@dataclass(frozen=True)
class BlockTerm:
    name: str
    export: bool                                     # True: counts exported energy; False: imported energy
    slots: Tuple[int, ...]                           # the intervals of one day that the charge applies to
    sizes: Tuple[Optional[float], ...]               # kWh in each block; None for the last, unlimited one
    costs: Tuple[float, ...]                         # what a kWh in each block adds to the bill (negative: a credit)


@dataclass(frozen=True)
class DemandTerm:
    name: str
    key: str
    unit: str                                        # kW or kVA
    buckets: Tuple[Tuple[int, ...], ...]             # intervals measured together (a 30-minute average from 5-minute data)
    cost_per_unit: float                             # one more unit of peak, over every month it will be billed for
    monthly_cost_per_unit: float
    months_billed: int
    floor: float                                     # a peak already set, or the minimum chargeable demand
    floor_given: bool
    period: str                                      # the calendar month, "rolling 12 months" or "this bill"


@dataclass(frozen=True)
class PriceModel:
    import_price: Tuple[float, ...]
    export_price: Tuple[float, ...]                  # what a kWh exported earns
    blocks: Tuple[BlockTerm, ...]
    demands: Tuple[DemandTerm, ...]
    warnings: Tuple[str, ...]


def _taxed(tariff: Tariff, charge: Charge) -> float:
    """What turns an amount as a charge states it into the amount with tax."""
    if not charge.taxable:
        return 1.0
    included = tariff.prices_include_tax if charge.tax_included is None else charge.tax_included
    return 1.0 if included else 1.0 + float(tariff.tax_rate)


def _on_tariff_basis(tariff: Tariff, charge: Charge) -> float:
    """What turns a charge's amount into the tax basis of its price list, which is the basis discounts are taken on."""
    included = tariff.prices_include_tax if charge.tax_included is None else charge.tax_included
    if not charge.taxable or included == tariff.prices_include_tax:
        return 1.0
    gross_up = 1.0 + float(tariff.tax_rate)
    return gross_up if tariff.prices_include_tax else 1.0 / gross_up


def _discount_cuts(tariff: Tariff) -> Tuple[float, float]:
    """What guaranteed discounts take off energy charges and off other charges, per unit of charge, tax included.

    Follows the bill calculator: a discount on usage is a share of the energy charges as first billed; a
    discount on the bill is a share of everything left after the discounts before it.
    """
    left_energy = left_other = 1.0
    cut_energy = cut_other = 0.0
    for charge in tariff.charges:
        if charge.kind != "discount" or charge.condition:
            continue
        share = float(charge.percent) / HUNDRED
        on_energy, on_other = (share, 0.0) if charge.applies_to == "usage" else (left_energy * share, left_other * share)
        left_energy, left_other = left_energy - on_energy, left_other - on_other
        cut_energy, cut_other = cut_energy + on_energy * _taxed(tariff, charge), cut_other + on_other * _taxed(tariff, charge)
    return cut_energy, cut_other


def _cost(tariff: Tariff, charge: Charge, rate: float, cut: float) -> float:
    """What one kWh (or one unit of demand) at a stated rate adds to the bill; negative for a credit."""
    amount = (-rate if charge.credit else rate) * float(charge.multiplier)
    discount = _on_tariff_basis(tariff, charge) * cut if charge.discountable and amount > 0 else 0.0
    return amount * (_taxed(tariff, charge) - discount)


def _one_rate(charge: Charge) -> Optional[float]:
    """The charge's single rate, when it has one: no blocks, or blocks that all carry the same rate."""
    rates = {float(block.rate) for block in charge.blocks} or {float(charge.rate)}
    return rates.pop() if len(rates) == 1 else None


def _tracked(charge: Charge) -> bool:
    """Whether a charge's blocks can be followed through a plan: counted per day, and dearer (or less generous) as they fill."""
    costs = [-float(block.rate) if charge.credit else float(block.rate) for block in charge.blocks]
    return bool(charge.blocks) and charge.block_period == "day" and costs == sorted(costs)


def _block_term(tariff: Tariff, charge: Charge, indices: Sequence[int], cut: float) -> BlockTerm:
    limits = [None if block.upto is None else float(block.upto) for block in charge.blocks]
    sizes = tuple(None if limit is None else limit - (limits[number - 1] or 0.0 if number else 0.0) for number, limit in enumerate(limits))
    return BlockTerm(charge.name, charge.register == EXPORT, tuple(indices), sizes, tuple(_cost(tariff, charge, float(block.rate), cut) for block in charge.blocks))


def _energy_terms(tariff: Tariff, slots: Sequence[Slot]) -> Tuple[List[float], List[float], List[BlockTerm], List[str]]:
    """A tariff's per-kWh charges: the import and export price it adds in each interval, its block terms, and warnings."""
    cut, _ = _discount_cuts(tariff)
    always: Dict[str, List[int]] = defaultdict(list)
    groups: Dict[str, Dict[str, List[int]]] = defaultdict(lambda: defaultdict(list))
    for position, charge in enumerate(tariff.charges):
        if charge.kind == "energy" and charge.register in (GENERAL, EXPORT):
            (groups[charge.register][charge.group] if charge.timed else always[charge.register]).append(position)
    buy, sell = [0.0] * len(slots), [0.0] * len(slots)
    in_block: Dict[Tuple[int, date], List[int]] = defaultdict(list)
    for index, slot in enumerate(slots):
        for register in (GENERAL, EXPORT):
            hit = list(always.get(register, ())) + [charge_at(tariff, members, slot) for members in groups.get(register, {}).values()]
            for position in hit:
                charge = tariff.charges[position]
                rate = _one_rate(charge)
                if rate is None and _tracked(charge):
                    in_block[(position, slot.day)].append(index)
                    continue
                cost = _cost(tariff, charge, float(charge.blocks[0].rate) if rate is None else rate, cut)
                if register == GENERAL:
                    buy[index] += cost
                else:
                    sell[index] -= cost                                               # a fee on exports lowers what exporting earns
    terms = [_block_term(tariff, tariff.charges[position], indices, cut) for (position, _), indices in in_block.items()]
    warnings = [f"{tariff.id}: '{charge.name}' has blocks per {charge.block_period} that a plan of a few days cannot follow; its first block's rate was used throughout"
                for charge in tariff.charges
                if charge.kind == "energy" and charge.register in (GENERAL, EXPORT) and _one_rate(charge) is None and not _tracked(charge)]
    return buy, sell, terms, warnings


def _measured_together(charge: Charge, slots: Sequence[Slot]) -> Dict[Tuple[int, int], List[Tuple[int, ...]]]:
    """The charge's measuring intervals that fall inside its time windows, by billing month, as the bill calculator forms them."""
    grouped: Dict[Tuple[date, int], List[int]] = defaultdict(list)
    for index, slot in enumerate(slots):
        grouped[(slot.day, slot.minute // charge.measure_minutes)].append(index)
    by_month: Dict[Tuple[int, int], List[Tuple[int, ...]]] = defaultdict(list)
    for (day, number), members in grouped.items():
        first = slots[members[0]]
        if charge.applies(first.month, number * charge.measure_minutes, first.weekday, first.workday):
            by_month[(day.year, day.month)].append(tuple(members))
    return by_month


def _demand_terms(tariff: Tariff, slots: Sequence[Slot], peaks_so_far: Mapping[str, float]) -> Tuple[List[DemandTerm], List[str]]:
    _, cut = _discount_cuts(tariff)
    terms: List[DemandTerm] = []
    warnings: List[str] = []
    for charge in tariff.charges:
        if charge.kind != "demand":
            continue
        by_month = _measured_together(charge, slots)
        if not by_month:
            continue
        key, rolling = charge.quantity_key(), charge.reset == "rolling_12_months"
        spans = sorted(by_month.items()) if charge.reset == "month" else [((0, 0), [bucket for _, buckets in sorted(by_month.items()) for bucket in buckets])]
        for position, ((year, month), buckets) in enumerate(spans):
            days = float(calendar.monthrange(year, month)[1]) if year else DAYS_PER_MONTH
            monthly = _cost(tariff, charge, float(charge.rate), cut) * (days if charge.per == "day" else 1.0)
            given = position == 0 and key in peaks_so_far
            floor = max(float(charge.minimum), float(peaks_so_far[key]) if given else 0.0)
            billed = ROLLING_MONTHS if rolling else 1
            period = "rolling 12 months" if rolling else f"{year}-{month:02d}" if year else "this bill"
            terms.append(DemandTerm(charge.name, key, charge.unit, tuple(buckets), monthly * billed, monthly, billed, floor, given, period))
            if not given:
                warnings.append(f"{tariff.id}: no peak so far was given for '{charge.name}' ({key}, {period}), so the plan counts the peak from "
                                f"{floor:g} {charge.unit}; if a higher peak has already been set, shaving below it is worth nothing")
        if min(slot.interval.minutes for slot in slots) > charge.measure_minutes:
            warnings.append(f"{tariff.id}: '{charge.name}' is measured over {charge.measure_minutes} minutes but the plan works in longer steps, "
                            "so a short spike inside a step is not seen")
    return terms, warnings


def price_model(tariffs: Sequence[Tariff], usage: IntervalUsage, holidays: Optional[Mapping[str, Holidays]] = None,
                extra_import: Optional[Sequence[float]] = None, extra_export: Optional[Sequence[float]] = None,
                peaks_so_far: Optional[Mapping[str, float]] = None) -> PriceModel:
    """Prices, block terms and demand terms for the intervals of `usage` under the price lists given.

    `extra_import` and `extra_export` add a price per kWh for each interval on top of the price lists: a forecast
    of wholesale prices, say.  They are taken as final amounts, tax included.
    """
    count = len(usage.intervals)
    buy, sell = list(extra_import or [0.0] * count), list(extra_export or [0.0] * count)
    warnings: List[str] = []
    blocks: List[BlockTerm] = []
    demands: List[DemandTerm] = []
    for tariff in tariffs:
        slots = clock_slots(tariff, usage, (holidays or {}).get(tariff.holidays, Holidays()).dates)
        more_buy, more_sell, terms, energy_warnings = _energy_terms(tariff, slots)
        buy, sell = [a + b for a, b in zip(buy, more_buy)], [a + b for a, b in zip(sell, more_sell)]
        demand_terms, demand_warnings = _demand_terms(tariff, slots, peaks_so_far or {})
        blocks.extend(terms)
        demands.extend(demand_terms)
        warnings.extend(energy_warnings + demand_warnings)
    return PriceModel(tuple(buy), tuple(sell), tuple(blocks), tuple(demands), tuple(dict.fromkeys(warnings)))
