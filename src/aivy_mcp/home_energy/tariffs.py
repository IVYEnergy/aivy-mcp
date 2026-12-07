"""A household's tariff: read into the calculator's form, and refused when it is not a household's."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

from aivy_mcp.home_energy import records
from aivy_mcp.tariffkit.model import Charge, Tariff, TariffError, tariff_from_dict
from aivy_mcp.tariffkit.store import Store, load_store

DATA = Path(__file__).parent / "data"
HOUSEHOLD = "residential"
DAYS = {"all": "every day", "weekday": "Monday to Friday", "weekend": "Saturday and Sunday",
        "workday": "working days (Monday to Friday except public holidays)", "non_workday": "weekends and public holidays"}


@lru_cache(maxsize=1)
def reference_store() -> Store:
    """The small tables shipped with the package: public holidays, networks, postcodes, retailers."""
    store = load_store(DATA)
    if store.problems:
        raise RuntimeError("the reference tables shipped with aivy-mcp cannot be read: " + "; ".join(store.problems[:3]))
    return store


def household_tariff(record: Mapping[str, Any], allow_unmodelled: bool = False) -> Tariff:
    """The tariff a record describes, or a ValueError saying why it cannot be planned with.

    Business tariffs and demand charges are refused on purpose: these tools are for homes. A record with parts
    that are not captured is refused too, except where the caller only recomputes a bill with it.
    """
    if not isinstance(record, Mapping):
        raise ValueError("the tariff must be an object (see get_home_energy_guide for its shape)")
    try:
        tariff = tariff_from_dict(records.clean(record))
    except TariffError as error:
        raise ValueError(f"the tariff cannot be read: {error}") from error
    if tariff.customer_class != HOUSEHOLD:
        raise ValueError(f"these tools plan for a household; this tariff is for '{tariff.customer_class}' customers and is not handled here")
    if any(charge.kind == "demand" for charge in tariff.charges):
        raise ValueError("this tariff has a demand charge; household planning here does not handle demand charges")
    if tariff.unmodelled and not allow_unmodelled:
        raise ValueError("parts of this tariff are not captured, so a plan on it would mislead: " + "; ".join(tariff.unmodelled[:3]))
    return tariff


def still_needed(tariff: Tariff) -> list[str]:
    """What stands between this tariff and a plan: hours its source does not state, and parts that are not captured."""
    needed = [f"the hours of '{name}' are not known: take them from the published plan (find_retail_plan) or the plan's fact sheet"
              for name in tariff.unknown_hours()]
    return needed + [f"not captured: {part}" for part in tariff.unmodelled]


def summary(tariff: Tariff, confirmed_by_bill: bool, not_on_the_bill: Sequence[str] = ()) -> dict[str, Any]:
    """What a reply says about the tariff a figure rests on. `not_on_the_bill` names the charges the confirming bill had no line for."""
    return {"name": tariff.name, "provider": tariff.provider, "clock": tariff.clock, "timezone": tariff.timezone,
            "confirmed_by_bill": confirmed_by_bill, "not_on_the_bill": list(not_on_the_bill), "source": dict(tariff.source),
            "hours_unknown": list(tariff.unknown_hours()), "caveats": list(tariff.caveats)}


def _clock(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _applies(charge: Charge) -> str:
    if charge.otherwise:
        return "at all other times"
    if charge.hours_unknown:
        return "hours not stated by the source"
    parts = []
    for clause in charge.when:
        spans = ", ".join(f"{_clock(start)}-{_clock(end)}" for start, end in clause.spans) or "all day"
        months = f", months {','.join(str(month) for month in clause.months)}" if clause.months else ""
        parts.append(f"{DAYS[clause.days]} {spans}{months}")
    return "; ".join(parts) or "at all times"


def _price(charge: Charge) -> str:
    if charge.kind == "fixed":
        return f"{charge.rate} per {charge.per}"
    if charge.kind == "discount":
        return f"{charge.percent} per cent off the {charge.applies_to}" + (f", only if: {charge.condition}" if charge.condition else "")
    if charge.blocks:
        steps = [f"{'above that' if block.upto is None else 'up to ' + str(block.upto) + ' kWh'} {block.rate}" for block in charge.blocks]
        return f"per kWh by {charge.block_period}: " + ", ".join(steps)
    return f"{charge.rate} per kWh"


def describe(tariff: Tariff) -> list[str]:
    """Each charge in a line, as the record states it: the name, the price, when it applies."""
    basis = f"including {tariff.tax_name}" if tariff.prices_include_tax else f"before {tariff.tax_name}"
    lines = []
    for charge in tariff.charges:
        text = f"{charge.name}: {_price(charge)}"
        if charge.kind == "energy":
            paid = "paid to the customer" if charge.credit else "charged"
            where = "" if charge.register == "general" else f" on {charge.register}"
            text += f" ({paid}{where}; {_applies(charge)})"
        lines.append(text)
    return [f"prices are {basis}; hours are on the '{tariff.clock}' clock in {tariff.timezone}", *lines]
