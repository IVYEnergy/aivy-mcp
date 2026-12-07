"""What a household tariff record may hold, and nothing else.

A tariff is written by an assistant from a bill, or taken from a retailer's published plan. Either way it is
text from outside, and it is kept on the owner's computer and repeated in every plan. So before a record is
read it is copied field by field: fields a household tariff does not have are refused (which keeps a name, an
address or a meter number from riding along), business parts are refused with the reason, text is kept short,
and a long run of digits in a text field is taken for an account or meter number and refused.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

RECORD_FIELDS = frozenset({"id", "market", "jurisdiction", "distributor", "kind", "customer_class", "name", "provider", "valid_from", "valid_to",
                           "timezone", "clock", "tax", "currency", "holidays", "charges", "source", "notes", "caveats", "unmodelled"})
RECORD_TEXT = ("id", "market", "jurisdiction", "distributor", "kind", "customer_class", "name", "provider", "valid_from", "valid_to", "timezone",
               "clock", "currency", "holidays")
RECORD_LISTS = ("notes", "caveats", "unmodelled")
IGNORED = frozenset({"extra"})                         # carried by published plan records; never read, so dropped
CHARGE_FIELDS = frozenset({"kind", "name", "rate", "per", "register", "period", "group", "when", "otherwise", "hours_unknown", "blocks",
                           "block_period", "credit", "taxable", "tax_included", "requires_register", "percent", "applies_to", "condition",
                           "discountable", "key"})
CHARGE_TEXT = ("kind", "name", "per", "register", "period", "group", "block_period", "requires_register", "applies_to", "condition", "key")
BUSINESS_FIELDS = frozenset({"factors", "multiplier", "multiply_by", "unit", "measure_minutes", "reset", "minimum"})
WHEN_FIELDS = frozenset({"days", "times", "months"})
BLOCK_FIELDS = frozenset({"upto", "rate"})
TAX_FIELDS = frozenset({"name", "rate", "included"})
SOURCE_FIELDS = frozenset({"title", "publisher", "url", "retrieved", "last_updated", "note"})
TEXT_LIMIT = 300
MAX_CHARGES, MAX_WINDOWS, MAX_BLOCKS, MAX_NOTES = 60, 24, 12, 40
MAX_RECORD_CHARS = 60_000
ID_LIKE = re.compile(r"\d{9,}")                        # account, meter and phone numbers; plan ids and dates are shorter
SCALARS = (str, int, float, bool, type(None))


def _fields(raw: Any, allowed: frozenset, where: str, ignored: frozenset = frozenset()) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where} must be an object")
    business = sorted(str(key) for key in raw if key in BUSINESS_FIELDS)
    if business:
        raise ValueError(f"{where}: {', '.join(business)} belong to business tariffs (loss factors, demand charges), which these tools do not handle")
    extra = sorted(str(key) for key in raw if key not in allowed and key not in ignored)
    if extra:
        raise ValueError(f"{where}: {', '.join(extra[:8])} {'is' if len(extra) == 1 else 'are'} not part of a household tariff; "
                         f"its fields are: {', '.join(sorted(allowed))}")
    return {str(key): value for key, value in raw.items() if key in allowed}


def _text(value: Any, where: str, digits: bool = True) -> Any:
    """A short piece of text (None is kept as it is). A long run of digits is refused: it looks like something that identifies a person."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{where} must be text")
    text = str(value)
    if len(text) > TEXT_LIMIT:
        raise ValueError(f"{where} is longer than {TEXT_LIMIT} characters: shorten it")
    if digits and ID_LIKE.search(text):
        raise ValueError(f"{where} holds a long number that looks like an account, meter or phone number: leave identifying details out")
    return value


def _scalars(raw: Mapping[str, Any], where: str) -> dict[str, Any]:
    for key, value in raw.items():
        if not isinstance(value, SCALARS) or (isinstance(value, str) and len(value) > TEXT_LIMIT):
            raise ValueError(f"{where}: '{key}' must be a number, true or false, or a short text")
    return dict(raw)


def _list(raw: Any, where: str, limit: int) -> list:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)) or len(raw) > limit:
        raise ValueError(f"{where} must be a list of at most {limit} entries")
    return list(raw)


def _window(raw: Any, where: str) -> dict[str, Any]:
    window = _fields(raw, WHEN_FIELDS, where)
    times = [[_text(part, f"{where} times") for part in _list(pair, f"{where} times", 2)] for pair in _list(window.get("times"), f"{where} times", MAX_BLOCKS)]
    months = [month for month in _list(window.get("months"), f"{where} months", 12) if isinstance(month, int) and not isinstance(month, bool)]
    if len(months) != len(window.get("months") or ()):
        raise ValueError(f"{where}: months are whole numbers from 1 to 12")
    out: dict[str, Any] = {"days": _text(window.get("days", "all"), f"{where} days")}
    return {**out, **({"times": times} if times else {}), **({"months": months} if months else {})}


def _charge(raw: Any, number: int) -> dict[str, Any]:
    where = f"charge {number}"
    if isinstance(raw, Mapping) and raw.get("kind") == "demand":
        raise ValueError("this tariff has a demand charge; household planning here does not handle demand charges")
    charge = _fields(raw, CHARGE_FIELDS, where)
    where = f"charge {number} ({str(charge.get('name', ''))[:40]})"
    out = _scalars({key: value for key, value in charge.items() if key not in ("when", "blocks")}, where)
    for key in CHARGE_TEXT:
        if key in out:
            out[key] = _text(out[key], f"{where}: '{key}'")
    if charge.get("when") is not None:
        out["when"] = [_window(window, f"{where} when") for window in _list(charge["when"], f"{where}: 'when'", MAX_WINDOWS)]
    if charge.get("blocks") is not None:
        out["blocks"] = [_scalars(_fields(block, BLOCK_FIELDS, f"{where} blocks"), f"{where} blocks")
                         for block in _list(charge["blocks"], f"{where}: 'blocks'", MAX_BLOCKS)]
    return out


def clean(record: Any) -> dict[str, Any]:
    """A copy of a tariff record that holds only what a household tariff has; ValueError says what was refused and why."""
    known = _fields(record, RECORD_FIELDS, "the tariff", IGNORED)
    out: dict[str, Any] = {key: _text(known[key], f"the tariff's '{key}'") for key in RECORD_TEXT if key in known}
    if "tax" in known:
        out["tax"] = _scalars(_fields(known["tax"], TAX_FIELDS, "the tariff's tax"), "the tariff's tax")
    if "source" in known:
        source = _fields(known["source"], SOURCE_FIELDS, "the tariff's source")
        out["source"] = {key: _text(value, f"the source's '{key}'", digits=key != "url") for key, value in source.items()}
    for key in RECORD_LISTS:
        if key in known:
            out[key] = [_text(item, f"the tariff's {key}") for item in _list(known[key], f"the tariff's {key}", MAX_NOTES)]
    if "charges" in known:
        out["charges"] = [_charge(charge, number) for number, charge in enumerate(_list(known["charges"], "the tariff's charges", MAX_CHARGES), start=1)]
    if len(json.dumps(out, default=str)) > MAX_RECORD_CHARS:
        raise ValueError("the tariff is too long to be one household's price list")
    return out


__all__ = ["clean"]
