"""Turn a published Australian retail plan (Consumer Data Right "plan detail", version 3) into a tariff record.

Retailers fill the published format in differently, so this reader is strict.  Whatever it can read with
certainty becomes charges; whatever it cannot is written into the record in plain words:

- `unmodelled`: parts that change the bill and could not be captured (demand charges, uneven seasons...).
  A record with any of these is refused by the calculator.
- `caveats`: things left out that the reader of a result must be told (feed-in tiers, fixed credits).
- `notes`: who may take the plan and on what terms.

Checked against regulated prices on 2026-11-22: published unit prices and daily supply charges exclude GST
(standing offers times 1.1 equal the DMO tariff caps and the Victorian Default Offer to four decimals).
"""
from __future__ import annotations

import calendar
import re
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .model import TariffError, tariff_from_dict

PUBLISHER = "Australian Energy Regulator, energy product reference data (Consumer Data Right)"
DETAIL_URL = "https://cdr.energymadeeasy.gov.au/{code}/cds-au/v1/energy/plans/{plan_id}"
TAX = {"name": "GST", "rate": 0.1, "included": False}
CUSTOMER = {"RESIDENTIAL": "residential", "BUSINESS": "small_business"}
PERIOD_LABEL = {"PEAK": "peak", "OFF_PEAK": "offpeak", "SHOULDER": "shoulder", "SHOULDER1": "shoulder1", "SHOULDER2": "shoulder2"}
BLOCK_PERIOD = {"P1D": "day", "P1M": "month", "P3M": "quarter", "P1Y": "year"}
WEEKDAYS = {"MON", "TUE", "WED", "THU", "FRI"}
WEEKEND = {"SAT", "SUN"}
HOLIDAY = "PUBLIC_HOLIDAYS"
INCLUSIVE_END_MINUTES = (29, 59)                     # "20:59" is how many retailers write "until 21:00"
MAX_PLAUSIBLE_DISCOUNT = 50.0                        # per cent; anything larger is taken for a data-entry slip, not applied
# Wording retailers use for plans billed at wholesale prices; their published rates are only estimates.
WHOLESALE_BILLING = re.compile(
    r"[^.]*(wholesale[- ]linked|pass(es)? through wholesale|charged at the same wholesale|5[- ]min(ute)? wholesale|wholesale spot|"
    r"wholesale prices? \(estimate|wholesale \(estimate|estimate only)[^.]*", re.IGNORECASE)
SECOND_CIRCUIT = re.compile(r"(?:load|cl|tariff)\s*(?:2|ii)\b(?!\s*(?:hours?|hrs?))", re.IGNORECASE)
FIRST_CIRCUIT = re.compile(r"(?:load|cl)\s*1\b", re.IGNORECASE)
MINUTES_PER_DAY = 1440
NOTE_LIMIT = 300
NON_LEAP_YEAR = 2027


class PlanError(ValueError):
    """A part of a plan cannot be read with certainty; the message says which and why."""


def _clock(text: str) -> int:
    hours, minutes = str(text).split(":")[:2]
    return int(hours) * 60 + int(minutes)


def _times(start: str, end: str) -> Optional[List[str]]:
    """A published window as ["HH:MM", "HH:MM"] with the end excluded, or None for the whole day."""
    first, last = _clock(start), _clock(end)
    if last % 30 in INCLUSIVE_END_MINUTES:
        last += 1
    if first == last % MINUTES_PER_DAY:
        return None
    return [f"{first // 60:02d}:{first % 60:02d}", f"{last // 60:02d}:{last % 60:02d}"]


def _day_type(days: Sequence[str], holidays_named: bool) -> str:
    named = set(days)
    plain = named - {HOLIDAY}
    if not named or plain == WEEKDAYS | WEEKEND:
        return "all"
    if plain == WEEKDAYS and HOLIDAY not in named:
        return "workday" if holidays_named else "weekday"
    if plain == WEEKEND:
        return "non_workday" if HOLIDAY in named else "weekend"
    raise PlanError(f"time window for an unusual set of days {sorted(named)}")


def _months(start: Optional[str], end: Optional[str]) -> List[int]:
    """Calendar months a tariff period covers ([] for the whole year); only whole months can be read."""
    if not start or not end:
        return []
    (start_month, start_day), (end_month, end_day) = ([int(part) for part in text.split("-")[-2:]] for text in (start, end))
    if start_day != 1 or end_day < calendar.monthrange(NON_LEAP_YEAR, end_month)[1]:
        raise PlanError(f"a season that does not follow whole months ({start} to {end})")
    months = [(start_month - 1 + offset) % 12 + 1 for offset in range((end_month - start_month) % 12 + 1)]
    return [] if len(months) == 12 else months


def _priced(rates: Sequence[Mapping[str, Any]], period: Optional[str]) -> Dict[str, Any]:
    """A single rate, or blocks when the published rates step up with volume (a volume is the size of its block)."""
    if not rates:
        raise PlanError("a charge with no rate")
    if any(str(rate.get("measureUnit") or "KWH").upper() != "KWH" for rate in rates):
        raise PlanError("a usage rate in a unit other than kWh")
    prices = [float(rate["unitPrice"]) for rate in rates]
    if len(set(prices)) == 1:
        return {"rate": prices[0]}
    if period not in BLOCK_PERIOD or any(not rate.get("volume") for rate in rates[:-1]):
        raise PlanError("stepped rates without clear block sizes or block period")
    blocks: List[Dict[str, Any]] = []
    limit = 0.0
    for rate, price in zip(rates[:-1], prices[:-1]):
        limit += float(rate["volume"])
        blocks.append({"upto": limit, "rate": price})
    return {"blocks": blocks + [{"rate": prices[-1]}], "block_period": BLOCK_PERIOD[period]}


def _when(windows: Sequence[Mapping[str, Any]], months: Sequence[int], holidays_named: bool, caveats: List[str]) -> List[Dict[str, Any]]:
    clauses: List[Dict[str, Any]] = []
    for window in windows:
        if not window.get("days"):
            caveats.append("A time window was published without days of the week and was read as every day.")
        clause: Dict[str, Any] = {"days": _day_type(window.get("days") or (), holidays_named)}
        times = _times(window["startTime"], window["endTime"])
        if times:
            clause["times"] = [times]
        if months:
            clause["months"] = list(months)
        clauses.append(clause)
    return clauses


def _season_suffix(months: Sequence[int]) -> Tuple[str, str]:
    if not months:
        return "", ""
    return f"_m{months[0]:02d}_{months[-1]:02d}", f" ({calendar.month_abbr[months[0]]} to {calendar.month_abbr[months[-1]]})"


def _time_of_use(entries: Sequence[Mapping[str, Any]], months: Sequence[int], register: str, caveats: List[str]) -> List[Dict[str, Any]]:
    holidays_named = any(HOLIDAY in (window.get("days") or ()) for entry in entries for window in entry.get("timeOfUse") or ())
    key_suffix, name_suffix = _season_suffix(months)
    charges: List[Dict[str, Any]] = []
    used: Dict[str, int] = {}
    for entry in entries:
        label = PERIOD_LABEL.get(str(entry.get("type")), "other")
        used[label] = used.get(label, 0) + 1
        period = label + (f"_{used[label]}" if used[label] > 1 else "") + key_suffix
        charge = {"kind": "energy", "name": str(entry.get("displayName") or label) + name_suffix, "period": period, "register": register,
                  "when": _when(entry.get("timeOfUse") or (), months, holidays_named, caveats)}
        if not charge["when"]:
            raise PlanError("a time of use rate without time windows")
        charge.update(_priced(entry.get("rates") or (), entry.get("period")))
        charges.append(charge)
    return charges


def _general_charges(periods: Sequence[Mapping[str, Any]], caveats: List[str]) -> List[Dict[str, Any]]:
    """Supply and usage charges from the plan's tariff periods (one, or several whole-month seasons)."""
    rated = [period for period in periods if period.get("rateBlockUType") in ("singleRate", "timeOfUseRates")]
    if not rated:
        raise PlanError("no usage rates published")
    supplies = {float(period["dailySupplyCharge"]) for period in rated if period.get("dailySupplyCharge") is not None}
    if len(supplies) != 1:
        raise PlanError("a daily supply charge that is missing or changes by season")
    charges: List[Dict[str, Any]] = [{"kind": "fixed", "name": "Supply charge", "rate": supplies.pop(), "per": "day"}]
    for period in rated:
        months = _months(period.get("startDate"), period.get("endDate")) if len(rated) > 1 else []
        if len(rated) > 1 and not months:
            raise PlanError("several tariff periods that each claim the whole year")
        key_suffix, name_suffix = _season_suffix(months)
        if period["rateBlockUType"] == "timeOfUseRates":
            charges.extend(_time_of_use(period.get("timeOfUseRates") or (), months, "general", caveats))
            continue
        single = period.get("singleRate") or {}
        charge = {"kind": "energy", "name": "Usage" + name_suffix, "register": "general"}
        if months:
            charge.update({"period": "usage" + key_suffix, "when": [{"days": "all", "months": months}]})
        charge.update(_priced(single.get("rates") or (), single.get("period")))
        charges.append(charge)
    return charges


def _timed_controlled(entries: Sequence[Mapping[str, Any]], caveats: List[str]) -> List[Dict[str, Any]]:
    """A controlled load charged by time of day.  Retailers publish it as one entry, or as one entry per period."""
    rates = [rate for entry in entries for rate in entry.get("timeOfUseRates") or ()]
    register = "controlled_load_1"
    charges = [dict(charge, name=f"Controlled load: {charge['name']}") for charge in _time_of_use(rates, [], register, caveats)]
    supply = max((float(rate.get("dailySupplyCharge") or 0) for rate in rates), default=0.0)
    if supply:
        charges.append({"kind": "fixed", "name": "Controlled load supply charge", "rate": supply, "per": "day", "requires_register": register})
    caveats.append("The controlled load on this plan is charged by time of day: without interval data for that circuit its cost is indicative only.")
    return charges


def _controlled(entries: Sequence[Mapping[str, Any]], caveats: List[str]) -> List[Dict[str, Any]]:
    timed = [entry for entry in entries if entry.get("rateBlockUType") == "timeOfUseRates"]
    flat = [entry for entry in entries if entry.get("rateBlockUType") != "timeOfUseRates"]
    if timed and flat:
        raise PlanError("both a flat and a time of use controlled load are published")
    if timed:
        return _timed_controlled(timed, caveats)
    names = [str(entry.get("displayName") or "") for entry in flat]
    if len(names) != len(set(names)):
        raise PlanError("a controlled load published more than once (rates that change during the year)")
    charges: List[Dict[str, Any]] = []
    for position, (name, entry) in enumerate(zip(names, flat), start=1):
        name = name or f"Controlled load {position}"
        number = 2 if SECOND_CIRCUIT.search(name) else 1 if len(flat) == 1 or FIRST_CIRCUIT.search(name) else min(position, 2)
        register = f"controlled_load_{number}"
        single = entry.get("singleRate") or {}
        charges.append(dict({"kind": "energy", "name": name, "register": register}, **_priced(single.get("rates") or (), single.get("period"))))
        supply = float(single.get("dailySupplyCharge") or 0)
        if supply:
            charges.append({"kind": "fixed", "name": f"{name} supply charge", "rate": supply, "per": "day", "requires_register": register})
    registers = [charge["register"] for charge in charges if charge["kind"] == "energy"]
    if len(registers) != len(set(registers)):
        raise PlanError("two controlled load rates that cannot be told apart")
    return charges


def _feed_in(entries: Sequence[Mapping[str, Any]], caveats: List[str], notes: List[str]) -> List[Dict[str, Any]]:
    """The retailer's feed-in credit when exactly one plain rate is published; otherwise said in words, not guessed."""
    for entry in entries:
        if entry.get("payerType") != "RETAILER":
            notes.append(_trim(f"Government feed-in scheme, for customers already in it: {entry.get('displayName')}: {entry.get('description')}"))
    own = [entry for entry in entries if entry.get("payerType") == "RETAILER"]
    if not own:
        return []
    published = "; ".join(_trim(f"{entry.get('displayName')}: {entry.get('description')}", 120) for entry in own)
    rates = (own[0].get("singleTariff") or {}).get("rates") or ()
    if len(own) != 1 or own[0].get("tariffUType") != "singleTariff" or len(rates) != 1 or rates[0].get("volume"):
        caveats.append(_trim(f"Feed-in credits are NOT included: the plan publishes several feed-in rates, tiers or time bands ({published})."))
        return []
    return [{"kind": "energy", "name": "Solar feed-in credit", "register": "export", "rate": float(rates[0]["unitPrice"]), "credit": True, "taxable": False}]


def _discounts(entries: Sequence[Mapping[str, Any]], caveats: List[str]) -> List[Dict[str, Any]]:
    charges: List[Dict[str, Any]] = []
    for entry in entries:
        method = str(entry.get("methodUType"))
        name = str(entry.get("displayName") or "Discount")
        guaranteed = entry.get("type") == "GUARANTEED"
        words = "A guaranteed discount" if guaranteed else "A conditional discount"
        rate = float((entry.get(method) or {}).get("rate") or 0) if method in ("percentOfBill", "percentOfUse") else 0.0
        percent = round(rate * 100 if rate <= 1 else rate, 6)
        if rate <= 0:
            caveats.append(_trim(f"{words} is NOT included ({name}: {entry.get('description')})."))
            continue
        if percent > MAX_PLAUSIBLE_DISCOUNT:
            caveats.append(_trim(f"{words} published as {percent:g} per cent was NOT applied: a discount that large is more likely a data-entry slip ({name})."))
            continue
        if rate > 1:
            caveats.append(f"The discount '{name}' was published as {rate:g} and read as {rate:g} per cent.")
        charge = {"kind": "discount", "name": name, "percent": percent, "applies_to": "bill" if method == "percentOfBill" else "usage"}
        if not guaranteed:
            charge["condition"] = _trim(str(entry.get("description") or entry.get("category") or "conditions apply"))
        charges.append(charge)
    return charges


def _fees(entries: Sequence[Mapping[str, Any]], caveats: List[str]) -> List[Dict[str, Any]]:
    charges: List[Dict[str, Any]] = []
    for entry in entries:
        if entry.get("type") != "MEMBERSHIP":
            continue
        if entry.get("term") == "ANNUAL" and entry.get("amount"):
            charges.append({"kind": "fixed", "name": "Membership fee", "rate": float(entry["amount"]), "per": "year", "tax_included": True, "discountable": False})
            caveats.append(_trim(f"The membership fee is taken as published per year, GST included ({entry.get('description')})."))
        else:
            caveats.append(_trim(f"A membership fee is NOT included: its period is unclear ({entry.get('amount')}: {entry.get('description')})."))
    return charges


def _trim(text: str, limit: int = NOTE_LIMIT) -> str:
    clean = " ".join(str(text).split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _notes(plan: Mapping[str, Any], contract: Mapping[str, Any]) -> List[str]:
    notes = [f"Plan type: {str(plan.get('type', '')).lower()} offer; prices {'fixed' if contract.get('isFixed') else 'can change'} during the contract."]
    notes.extend(_trim(f"Eligibility: {item.get('information') or item.get('type')}") for item in contract.get("eligibility") or ())
    notes.extend(_trim(f"Incentive (not in the amounts): {item.get('displayName')}: {item.get('description')}") for item in contract.get("incentives") or ())
    if contract.get("greenPowerCharges"):
        notes.append("GreenPower is offered as an optional extra and is not in the amounts.")
    if contract.get("meterTypes"):
        notes.append("Meter types: " + ", ".join(contract["meterTypes"]))
    return notes


def _clock_setting(contract: Mapping[str, Any], caveats: List[str]) -> str:
    zone = contract.get("timeZone")
    if zone == "AEST":
        return "+10:00"
    if zone is None:
        caveats.append("The plan does not say which clock its time windows use; local time was assumed.")
    elif zone != "LOCAL":
        caveats.append(f"The plan names a clock for its time windows ({zone}) that is not understood; local time was assumed.")
    return "local"


def _local_day(stamp: Optional[str], timezone: str) -> Optional[str]:
    if not stamp:
        return None
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return moment.astimezone(ZoneInfo(timezone)).date().isoformat() if moment.tzinfo else moment.date().isoformat()


def _body(plan: Mapping[str, Any]) -> Tuple[List[Dict[str, Any]], List[str], List[str], List[str], str]:
    """Charges, notes, caveats and unmodelled parts of a plan, and the clock its windows use."""
    contract = plan.get("electricityContract") or {}
    notes, caveats, unmodelled = _notes(plan, contract), [], []
    periods = contract.get("tariffPeriod") or ()
    charges: List[Dict[str, Any]] = []
    try:
        charges.extend(_general_charges(periods, caveats))
    except (PlanError, KeyError, ValueError, TypeError) as error:
        unmodelled.append(f"Supply and usage charges could not be read with certainty: {error}.")
    for label, reader in (("Controlled load", lambda: _controlled(contract.get("controlledLoad") or (), caveats)),
                          ("Feed-in", lambda: _feed_in(contract.get("solarFeedInTariff") or (), caveats, notes)),
                          ("Discounts", lambda: _discounts(contract.get("discounts") or (), caveats)),
                          ("Fees", lambda: _fees(contract.get("fees") or (), caveats))):
        try:
            charges.extend(reader())
        except (PlanError, KeyError, ValueError, TypeError) as error:
            if label == "Controlled load":      # only matters to a customer who has one: their usage is then refused for want of a rate
                caveats.append(_trim(f"Controlled load rates are NOT included, because they could not be read with certainty ({error}). "
                                     "A customer with a controlled load cannot be priced on this plan."))
            else:
                unmodelled.append(f"{label} could not be read with certainty: {error}.")
    for period in periods:
        for demand in period.get("demandCharges") or ():
            unmodelled.append(_trim(f"Demand charge not captured ({demand.get('displayName')}, {demand.get('amount')} as published): {demand.get('description')}"))
    wording = WHOLESALE_BILLING.search(" . ".join(str(text or "") for text in (plan.get("displayName"), contract.get("terms"), contract.get("variation"))))
    if wording:
        unmodelled.append(_trim("Usage is billed at wholesale prices that change through the day, so the published rates are estimates and cannot give a bill. "
                                f"The plan says: '{' '.join(wording.group(0).split())}'"))
    if str(plan.get("customerType")) not in CUSTOMER:
        unmodelled.append(f"The plan is for a customer type that is not understood ({plan.get('customerType')}).")
    clock = _clock_setting(contract, caveats)
    return charges, notes, list(dict.fromkeys(caveats)), unmodelled, clock


def plan_to_record(plan: Mapping[str, Any], code: str, distributor: Mapping[str, Any], retrieved: str) -> Dict[str, Any]:
    """A tariff record for one published plan, sold in the given distribution network."""
    charges, notes, caveats, unmodelled, clock = _body(plan)
    plan_id = str(plan["planId"])
    timezone = distributor["timezone"]
    record: Dict[str, Any] = {
        "id": f"au.plan.{plan_id}.{distributor['id']}", "market": "AU", "jurisdiction": distributor["jurisdiction"], "distributor": distributor["id"],
        "kind": "retail_plan", "customer_class": CUSTOMER.get(str(plan.get("customerType")), "residential"), "name": str(plan.get("displayName") or plan_id),
        "provider": str(plan.get("brandName") or code), "valid_from": _local_day(plan.get("effectiveFrom"), timezone) or retrieved,
        "valid_to": _local_day(plan.get("effectiveTo"), timezone), "timezone": timezone, "clock": clock, "tax": TAX, "currency": "AUD",
        "holidays": distributor["holidays"], "charges": charges or [{"kind": "fixed", "name": "Supply charge (not read)", "rate": 0, "per": "day"}],
        "source": {"title": f"{plan.get('brandName')}: {plan.get('displayName')} (plan {plan_id})", "publisher": PUBLISHER,
                   "url": DETAIL_URL.format(code=code, plan_id=plan_id), "retrieved": retrieved, "last_updated": str(plan.get("lastUpdated") or "")},
        "notes": notes, "caveats": caveats, "unmodelled": unmodelled,
        "extra": {"plan_id": plan_id, "retailer_code": code, "plan_type": str(plan.get("type") or ""),
                  "pricing_model": str((plan.get("electricityContract") or {}).get("pricingModel") or "")},
    }
    try:
        tariff_from_dict(record)
    except TariffError as error:
        record["charges"] = [charge for charge in record["charges"] if charge["kind"] == "fixed" and charge["name"].startswith("Supply")] or [
            {"kind": "fixed", "name": "Supply charge (not read)", "rate": 0, "per": "day"}]
        record["unmodelled"] = unmodelled + [_trim("The published rates do not form a complete, unambiguous price list: " + "; ".join(error.problems[:3]))]
    return record
