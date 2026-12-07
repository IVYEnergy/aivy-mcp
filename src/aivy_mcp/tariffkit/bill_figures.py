"""The figures printed on a customer's bill, written down so that a price list can be checked against them.

A bill carries its own checks: each line prints a quantity, a rate and an amount, and the lines add up to a
total.  This module reads those figures exactly as they were typed, so that the number of decimals a figure
was printed with is known: a demand printed as 91.98 kVA may have been billed as 91.984, and no further off.

The file is JSON (see references/reading-a-bill.md):

    {"period": {"start": "2026-09-01", "end": "2026-09-30"}, "amounts_include_tax": true, "total_inc_tax": 125.50,
     "lines": [{"name": "Peak", "quantity": 100.00, "rate": 0.5000, "amount": 50.00}, ...]}

Rates are in currency units per kWh, per day and so on, like the rates of a tariff record.  A bill that prints
them in cents is written as printed with "rates_in_cents": true (or "rate_in_cents" on single lines).

Nothing that identifies the customer belongs in it: no name, address, account number or meter number.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Dict, Mapping, NoReturn, Optional, Sequence, Tuple

HALF = Decimal("0.5")
TOP_KEYS = frozenset({"period", "amounts_include_tax", "rates_in_cents", "total_inc_tax", "total_ex_tax", "lines", "quantities", "note"})
LINE_KEYS = frozenset({"name", "quantity", "rate", "rate_in_cents", "amount", "charge", "charges", "tariff", "outside", "taxable", "note"})
CENTS_TO_UNITS = -2                                  # a rate printed in cents, moved to currency units without losing a printed decimal
LARGEST_FIGURE = Decimal("1e12")                     # no bill prints a figure this large ...
MOST_DECIMALS = 9                                    # ... or one with more decimals than this


class FiguresError(ValueError):
    """The bill's figures were not written in a form that can be checked; the message says what is wrong."""


@dataclass(frozen=True)
class PrintedLine:
    name: str                                        # as printed on the bill
    amount: Optional[Decimal] = None                 # as printed; negative for credits (a plan confirmation prints none)
    quantity: Optional[Decimal] = None
    rate: Optional[Decimal] = None
    charges: Tuple[str, ...] = ()                    # the price list's lines it stands for
    tariff: str = ""                                 # which price list, when two stacked ones use the same name
    outside: bool = False                            # not part of any price list (a concession, a late fee): taken as printed
    taxable: bool = False                            # outside lines only: whether tax is charged on it


@dataclass(frozen=True)
class Figures:
    start: Optional[date]
    end: Optional[date]                              # last day included
    amounts_include_tax: Optional[bool]              # how the lines' rates and amounts are printed
    total_inc_tax: Optional[Decimal]
    total_ex_tax: Optional[Decimal]
    lines: Tuple[PrintedLine, ...]
    quantities: Mapping[str, Decimal]                # printed quantities that no line carries, by quantity key

    @property
    def rates_only(self) -> bool:
        """True for a plan confirmation: rates to compare, and no amount or total to recompute."""
        return self.total_inc_tax is None and self.total_ex_tax is None and all(line.amount is None for line in self.lines)


def half_step(value: Decimal) -> Decimal:
    """Half of the last decimal place a figure was written with: how far the unrounded figure may lie from it."""
    places = min(0, int(value.as_tuple().exponent))
    return HALF * Decimal(1).scaleb(places)


def _refuse(text: str) -> NoReturn:
    raise FiguresError(f"{text} is not a number that can be printed on a bill")


def _number(raw: Mapping[str, Any], key: str, where: str) -> Optional[Decimal]:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, Decimal) or not value.is_finite():
        raise FiguresError(f"{where}: '{key}' must be a number, written as printed and without quotes, not {value!r}")
    if abs(value) >= LARGEST_FIGURE or -int(value.as_tuple().exponent) > MOST_DECIMALS:
        raise FiguresError(f"{where}: '{key}' is not a figure a bill can print ({value}): copy it as printed, with the decimals printed")
    return value


def _flag(raw: Mapping[str, Any], key: str, where: str) -> Optional[bool]:
    value = raw.get(key)
    if value is not None and not isinstance(value, bool):
        raise FiguresError(f"{where}: '{key}' must be true or false, not {value!r}")
    return value


def _unknown(raw: Mapping[str, Any], allowed: frozenset, where: str) -> None:
    extra = sorted(set(raw) - allowed)
    if extra:
        raise FiguresError(f"{where}: {', '.join(extra)} is not understood; the fields are: {', '.join(sorted(allowed))}")


def _names(raw: Mapping[str, Any], where: str) -> Tuple[str, ...]:
    """The price list's lines a printed line stands for: 'charge' (one) or 'charges' (several); its own name when neither is given."""
    one, several = raw.get("charge"), raw.get("charges")
    if one is not None and several is not None:
        raise FiguresError(f"{where}: give 'charge' or 'charges', not both")
    if one is not None:
        several = [one]
    if several is None:
        return ()
    if not isinstance(several, list) or not several or not all(isinstance(name, str) and name.strip() for name in several):
        raise FiguresError(f"{where}: 'charge' is the name of one line of the price list, 'charges' a list of such names")
    return tuple(several)


def _line(raw: Any, number: int, cents: bool = False) -> PrintedLine:
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"].strip():
        raise FiguresError(f"line {number}: each printed line is an object with at least a 'name'")
    where = f"line {number} ({raw['name']})"
    _unknown(raw, LINE_KEYS, where)
    amount, quantity, rate = (_number(raw, key, where) for key in ("amount", "quantity", "rate"))
    in_cents = _flag(raw, "rate_in_cents", where)
    if rate is not None and (cents if in_cents is None else in_cents):
        rate = rate.scaleb(CENTS_TO_UNITS)
    charges = _names(raw, where)
    outside = bool(_flag(raw, "outside", where))
    if amount is None and rate is None:
        raise FiguresError(f"{where}: a printed line needs an amount or a rate")
    if outside and (charges or raw.get("tariff") or amount is None):
        raise FiguresError(f"{where}: a line marked outside is not part of any price list: it has an amount and names no charge")
    if raw.get("taxable") is not None and not outside:
        raise FiguresError(f"{where}: 'taxable' is only for lines marked outside; for the others the price list says it")
    if len(charges) > 1 and (quantity is not None or rate is not None):
        raise FiguresError(f"{where}: a printed line that stands for several charges cannot carry one quantity or rate; "
                           "give the quantities under 'quantities', by quantity key")
    return PrintedLine(name=raw["name"].strip(), amount=amount, quantity=quantity, rate=rate, charges=charges, tariff=str(raw.get("tariff") or ""),
                       outside=outside, taxable=bool(_flag(raw, "taxable", where)))


def _period(raw: Any) -> Tuple[Optional[date], Optional[date]]:
    if raw is None:
        return None, None
    try:
        start, end = date.fromisoformat(str(raw["start"])), date.fromisoformat(str(raw["end"]))
    except (KeyError, TypeError, ValueError) as error:
        raise FiguresError('period: write it as {"start": "2026-09-01", "end": "2026-09-30"}, with the last day included') from error
    if end < start:
        raise FiguresError("period: the end is before the start")
    return start, end


def _quantities(raw: Any) -> Dict[str, Decimal]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise FiguresError("quantities: an object of quantity key to printed quantity")
    found = {str(key): _number(raw, key, "quantities") for key in raw}
    negative = sorted(key for key, value in found.items() if value is None or value < 0)
    if negative:
        raise FiguresError("quantities: these must be numbers of zero or more: " + ", ".join(negative))
    return {key: value for key, value in found.items() if value is not None}


def _check_whole(figures: Figures, lines: Sequence[PrintedLine]) -> None:
    if not lines and figures.total_inc_tax is None and figures.total_ex_tax is None:
        raise FiguresError("nothing to check: give the bill's printed lines, its total, or both")
    if lines and figures.amounts_include_tax is None:
        raise FiguresError("amounts_include_tax: say true or false, as the bill prints its rates and line amounts (it usually says 'including GST' or 'excluding GST')")
    without = sorted(line.name for line in lines if line.amount is None)
    if not figures.rates_only and without:
        raise FiguresError("a bill prints an amount on every line, and without it the lines cannot be added up to the total: " + ", ".join(without) +
                           ". To compare rates only (a plan confirmation), leave out every amount and the total")
    if not figures.rates_only and figures.start is None:
        raise FiguresError('period: a bill is recomputed for its own dates; give {"start": ..., "end": ...} with the last day included')
    negative = sorted(line.name for line in lines if (line.quantity is not None and line.quantity < 0) or (line.rate is not None and line.rate < 0))
    if negative:
        raise FiguresError("quantities and rates are written without a sign (only an amount is negative, for a credit): " + ", ".join(negative))


def read_figures(text: str) -> Figures:
    """The figures of one bill from JSON text, or FiguresError saying what cannot be checked."""
    try:
        raw = json.loads(text, parse_float=Decimal, parse_int=Decimal, parse_constant=_refuse)
    except json.JSONDecodeError as error:
        raise FiguresError(f"the bill figures are not valid JSON: {error}") from error
    if not isinstance(raw, dict):
        raise FiguresError("the bill figures must be an object with 'period', 'lines' and the bill's total")
    _unknown(raw, TOP_KEYS, "bill figures")
    listed = raw.get("lines") or []
    if not isinstance(listed, list):
        raise FiguresError("lines: a list of the bill's printed lines")
    cents = bool(_flag(raw, "rates_in_cents", "bill figures"))
    lines = tuple(_line(line, number, cents) for number, line in enumerate(listed, start=1))
    start, end = _period(raw.get("period"))
    figures = Figures(start=start, end=end, amounts_include_tax=_flag(raw, "amounts_include_tax", "bill figures"),
                      total_inc_tax=_number(raw, "total_inc_tax", "bill figures"), total_ex_tax=_number(raw, "total_ex_tax", "bill figures"),
                      lines=lines, quantities=_quantities(raw.get("quantities")))
    _check_whole(figures, lines)
    return figures
