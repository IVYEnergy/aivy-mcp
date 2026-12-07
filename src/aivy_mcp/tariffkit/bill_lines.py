"""Which line of a price list each printed line of a bill stands for, and the quantities the bill prints.

The calculator names its lines after the charges of the price list ("Peak", or "Usage, block 2" for one block
of a stepped charge).  A printed line is tied to those by name; from the tie follow the quantity key that
feeds the charge, its rate, and whether tax applies to it.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple

from .bill_figures import Figures, FiguresError, PrintedLine, half_step
from .calc import Line, block_name
from .model import Charge, Tariff
from .quantities import block_key

MEASURED = ("energy", "demand")                      # kinds whose quantity is a rounded measurement, not a count of days or months
KNOWN_NAMES_SHOWN = 30


@dataclass(frozen=True)
class Target:
    """One line the calculator can produce from a price list: a charge, one block of a stepped charge, or all its blocks."""

    tariff_id: str
    name: str
    kind: str                                        # fixed | energy | demand | discount
    register: str                                    # general | export | controlled_load_1 ...
    key: str                                         # the quantity key that feeds it ("" for fixed charges and discounts)
    rate: Optional[Decimal]                          # None where one rate does not describe it (a discount, all blocks together)
    multiplier: Decimal
    taxable: bool
    tax_included: bool
    tax_rate: Decimal
    members: Tuple[str, ...]                         # names of the computed lines it stands for
    conditional: bool = False                        # a discount the calculator shows and never applies


Resolved = Tuple[PrintedLine, Tuple[Target, ...], Tuple[str, ...]]      # a printed line, what it stands for, names nothing answers to


def same(first: str, second: str) -> bool:
    """Names compared the way a reader would: case and spacing do not matter."""
    return " ".join(first.split()).casefold() == " ".join(second.split()).casefold()


def on_basis(amount: Decimal, taxable: bool, tax_included: bool, tax_rate: Decimal, wanted: bool) -> Decimal:
    """An amount or rate restated with tax (wanted) or without it; untaxed items are the same on both."""
    if not taxable or tax_included == wanted:
        return amount
    return amount * (1 + tax_rate) if wanted else amount / (1 + tax_rate)


def _target(tariff: Tariff, charge: Charge, name: str, key: str, rate: Optional[Decimal], members: Tuple[str, ...]) -> Target:
    included = tariff.prices_include_tax if charge.tax_included is None else charge.tax_included
    return Target(tariff_id=tariff.id, name=name, kind=charge.kind, register=charge.register, key=key, rate=rate, multiplier=charge.multiplier, taxable=charge.taxable,
                  tax_included=included, tax_rate=tariff.tax_rate, members=members, conditional=bool(charge.condition))


def targets(tariffs: Sequence[Tariff]) -> Tuple[Target, ...]:
    """Every line the calculator can produce from these price lists."""
    found: List[Target] = []
    for tariff in tariffs:
        for charge in tariff.charges:
            key = charge.quantity_key() if charge.kind in MEASURED else ""
            if charge.blocks:
                names = tuple(block_name(charge.name, number) for number in range(1, len(charge.blocks) + 1))
                found.extend(_target(tariff, charge, name, block_key(key, number), block.rate, (name,))
                             for number, (name, block) in enumerate(zip(names, charge.blocks), start=1))
                found.append(_target(tariff, charge, charge.name, key, None, names))
            else:
                found.append(_target(tariff, charge, charge.name, key, None if charge.kind == "discount" else charge.rate, (charge.name,)))
    return tuple(found)


def resolve(line: PrintedLine, known: Sequence[Target]) -> Resolved:
    """The price list's lines a printed line stands for, and the names it gave that no price list has."""
    matched: List[Target] = []
    unknown: List[str] = []
    for name in line.charges or (line.name,):
        hits = [target for target in known if same(target.name, name) and (not line.tariff or target.tariff_id == line.tariff)]
        if len(hits) > 1:
            where = ", ".join(sorted({target.tariff_id for target in hits}))
            raise FiguresError(f"'{name}' is the name of {len(hits)} lines of the price lists ({where}): add \"tariff\" to the printed line "
                               "to say which price list is meant, or give the charges different names")
        if hits:
            matched.append(hits[0])
        else:
            unknown.append(name)
    return line, tuple(matched), tuple(unknown)


def known_names(known: Sequence[Target]) -> str:
    names = list(dict.fromkeys(target.name for target in known))
    return ", ".join(names[:KNOWN_NAMES_SHOWN]) + (f" and {len(names) - KNOWN_NAMES_SHOWN} more" if len(names) > KNOWN_NAMES_SHOWN else "")


def member_positions(matched: Sequence[Target], lines: Sequence[Line]) -> List[int]:
    """Where, among the computed lines, the lines are that a printed line's targets stand for."""
    return [position for target in matched for position, line in enumerate(lines)
            if line.tariff_id == target.tariff_id and any(same(line.name, name) for name in target.members)]


def target_of(line: Line, known: Sequence[Target]) -> Optional[Target]:
    """The single charge or block behind a computed line."""
    return next((target for target in known if target.tariff_id == line.tariff_id and target.members == (target.name,) and same(target.name, line.name)), None)


def _merged(key: str, first: Decimal, second: Decimal) -> Decimal:
    """Two printings of one quantity: they must agree to their printed decimals; the finer one is kept."""
    if abs(first - second) > half_step(first) + half_step(second):
        raise FiguresError(f"two different quantities are given for {key}: {first} and {second}")
    return first if first.as_tuple().exponent <= second.as_tuple().exponent else second


def printed_quantities(figures: Figures, resolved: Sequence[Resolved]) -> Dict[str, Decimal]:
    """The usage totals the bill prints, by the quantity key the calculator takes them under."""
    found: Dict[str, Decimal] = dict(figures.quantities)
    for line, matched, _ in resolved:
        if line.quantity is None or len(matched) != 1 or not matched[0].key:
            continue
        key = matched[0].key
        found[key] = _merged(key, found[key], line.quantity) if key in found else line.quantity
    return found
