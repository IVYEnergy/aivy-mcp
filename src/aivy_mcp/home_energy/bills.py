"""Prove a tariff against the owner's own bill.

A retailer's name does not say what a customer pays: existing contracts keep their own rates, and published
plan data leaves out parts that decide the bill. The bill does say it, and it checks itself: every line prints
a quantity, a rate and an amount, and the lines add up to a total. So a tariff read from a bill counts once the
bill has been recomputed from it and every printed figure has come out again.

Only prices, quantities and dates are read. A field that is not one of those is refused, which keeps names,
addresses, account and meter numbers out.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional

from aivy_mcp.home_energy.tariffs import household_tariff, reference_store, still_needed
from aivy_mcp.tariffkit.bill_check import check_bill
from aivy_mcp.tariffkit.bill_figures import Figures, FiguresError, read_figures
from aivy_mcp.tariffkit.bill_lines import resolve, same, targets
from aivy_mcp.tariffkit.calc import BillError, block_name
from aivy_mcp.tariffkit.model import Tariff
from aivy_mcp.tariffkit.quantities import QuantityError
from aivy_mcp.tariffkit.usage import IntervalUsage, UsageError

FIGURE_KEYS = frozenset({"quantity", "rate", "amount", "total_inc_tax", "total_ex_tax"})
FIGURES_INSIDE = "quantities"                          # an object whose every value is a printed figure
PRINTED_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
MAX_DEPTH = 6
MAX_BILL_CHARS = 120_000                               # a bill of several pages is a few thousand characters
MAX_LINES = 300
LONG_PARTS = ("computed_bill",)                        # left out of a reply: the lines already say what was recomputed
HOURS_KEPT = ("windows_fit", "data_covers_the_period", "summary", "problems", "clock_test", "rule")


def _figure(value: Any, where: str) -> str:
    """One printed figure as it goes into the JSON text: a string keeps the decimals it was printed with."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{where} must be a figure copied as printed, e.g. \"41.250\"")
    if isinstance(value, (int, float)):
        return json.dumps(value)
    text = str(value).strip()
    if not PRINTED_NUMBER.fullmatch(text):
        raise ValueError(f"{where} must be a figure copied as printed, digits only (e.g. \"41.250\", \"-12.00\"), not {value!r}")
    return text


def _text(value: Any, where: str, figure: bool, depth: int = 0) -> str:
    if depth > MAX_DEPTH:
        raise ValueError("the bill's figures are nested too deeply")
    if isinstance(value, Mapping):
        parts = [f"{json.dumps(str(key))}: " + _text(item, f"{where}.{key}" if where else str(key),
                                                      figure or key in FIGURE_KEYS or where == FIGURES_INSIDE, depth + 1)
                 for key, item in value.items()]
        return "{" + ", ".join(parts) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_text(item, f"{where}[{number}]", False, depth + 1) for number, item in enumerate(value, start=1)) + "]"
    return _figure(value, where) if figure else json.dumps(value)


def figures_text(bill: Mapping[str, Any] | str) -> str:
    """The bill's figures as the JSON text the checker reads.

    The number of decimals a figure was printed with is used (it says how much rounding the figure can hide), and
    a JSON number loses its trailing zeros on the way through a tool call. So figures may be given as strings
    ("41.250") and are written into the text exactly as they were typed.
    """
    if not isinstance(bill, (str, Mapping)):
        raise ValueError("the bill's figures must be an object with 'period', 'lines' and the bill's total")
    if isinstance(bill, Mapping) and isinstance(bill.get("lines"), (list, tuple)) and len(bill["lines"]) > MAX_LINES:
        raise ValueError(f"the bill's figures hold more than {MAX_LINES} lines: that is not one household bill")
    text = bill if isinstance(bill, str) else _text(bill, "", False)
    if len(text) > MAX_BILL_CHARS:
        raise ValueError("the bill's figures are too long to be one household bill")
    return text


def read(bill: Mapping[str, Any] | str) -> Figures:
    try:
        return read_figures(figures_text(bill))
    except FiguresError as error:
        raise ValueError(f"the bill's figures cannot be checked: {error}") from error
    except RecursionError:
        raise ValueError("the bill's figures are nested too deeply to be a bill") from None


def coverage(figures: Figures, tariff: Tariff) -> tuple[list[str], bool]:
    """The charges of the tariff that no printed line tests, and whether the bill prints any energy bought from the grid.

    A recomputed bill agrees with the tariff only on the lines it has. A tariff whose bill shows the supply charge
    alone has proven nothing about its usage rates, whatever they say; a charge with no line on the bill (nothing
    was exported in the evening, say) is consistent with the bill and still untested.
    """
    known = targets([tariff])
    owner: dict[str, str] = {}
    for charge in tariff.charges:
        for name in (charge.name, *(block_name(charge.name, number) for number in range(1, len(charge.blocks) + 1))):
            owner[" ".join(name.split()).casefold()] = charge.name
    tested: set[str] = set()
    bought = False
    for line in figures.lines:
        if line.outside:
            continue
        for target in resolve(line, known)[1]:
            compared = line.rate is not None or (line.quantity is not None and line.amount is not None)
            stands_for = owner.get(" ".join(target.name.split()).casefold())
            if stands_for and compared:
                tested.add(stands_for)
            if compared and target.kind == "energy" and target.register == "general" and line.quantity is not None and line.quantity > 0:
                bought = True
    untested = [charge.name for charge in tariff.charges
                if not any(same(charge.name, name) for name in tested) and not (charge.kind == "discount" and charge.condition)]
    return untested, bought


def _proof(reproduced: bool, bought: bool, untested: list[str]) -> str:
    if not reproduced:
        return "nothing is proven: the bill was not reproduced"
    if not bought:
        return ("the bill reproduces, but it prints no energy bought from the grid, so it proves no usage rate: use a bill with usage on it "
                "(with solar, one whose period has exports too)")
    if untested:
        return ("the bill reproduces, and proves the charges it has lines for. It has no line for: " + ", ".join(untested) +
                ". Those rates rest on the tariff as written: say where they come from (the published plan, a fact sheet), or check a bill that has them")
    return "the bill reproduces and has a line for every charge of the tariff"


def _hours_test(figures: Figures, tariff: Any, usage: IntervalUsage) -> dict[str, Any]:
    """Whether the kWh the site measured in each time window are the kWh the bill prints, and on which clock."""
    try:
        result = check_bill(figures, [tariff], holidays=reference_store().holidays, usage=usage, allow_unmodelled=True, clock_test=True)
    except (FiguresError, BillError, QuantityError, UsageError) as error:
        return {"windows_fit": False, "data_covers_the_period": False, "summary": f"The hours could not be tested: {error}", "problems": [str(error)]}
    kept = {key: result[key] for key in HOURS_KEPT if key in result}
    kept["note"] = ("measured by the site's own meter, not the retailer's: good enough to tell hours and clocks apart, "
                    "not to agree with the bill to the kWh")
    return kept


def check(record: Mapping[str, Any], bill: Mapping[str, Any] | str, usage: Optional[IntervalUsage] = None) -> dict[str, Any]:
    """Recompute the bill from the tariff and set every printed figure beside it.

    With `usage` (what the site measured over the bill's period) the hours and the clock are tested as well.
    Raises ValueError when the tariff is not a household's or the figures cannot be read.
    """
    tariff = household_tariff(record, allow_unmodelled=True)
    figures = read(bill)
    try:
        result = check_bill(figures, [tariff], holidays=reference_store().holidays, allow_unmodelled=True)
    except (FiguresError, BillError, QuantityError, UsageError) as error:
        raise ValueError(f"the bill cannot be recomputed: {error}") from error
    reply = {key: value for key, value in result.items() if key not in LONG_PARTS}
    reproduced = reply.get("reproduced") is True
    untested, bought = coverage(figures, tariff)
    needed = still_needed(tariff)
    reply.update({"proven_by_the_bill": reproduced and bought, "untested_charges": untested if reproduced else [],
                  "ready_for_planning": not needed and (reproduced or figures.rates_only and bool(reply.get("rates_match"))),
                  "still_needed": needed})
    if not figures.rates_only:
        reply["proof"] = _proof(reproduced, bought, untested)
    if usage is not None and not figures.rates_only:
        reply["hours_test"] = (_hours_test(figures, tariff, usage) if not tariff.unknown_hours() else
                               {"windows_fit": False, "summary": "The hours cannot be tested until the tariff states them."})
    return reply


__all__ = ["check", "coverage", "figures_text", "read"]
