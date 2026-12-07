"""Set a bill worked out from a price list beside the figures printed on the customer's bill.

This is how a price list read from a bill is proven.  The bill is recomputed from its own printed quantities,
and every printed rate, quantity and amount, and the total, must come out again.  With meter data in place of
the printed quantities, the same comparison tests the price list's time windows and its clock instead: the
kWh that fall in each window must be the kWh the bill prints for it.

Nothing is judged by eye.  Each comparison states the allowance it was held to, and the allowance follows
from how the bill was printed: a cent per line for rounding, plus what the rounding of a printed quantity can
hide (half of its last printed decimal place, times the rate).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .bill_clock import clock_test as run_clock_test
from .bill_figures import Figures, FiguresError, PrintedLine, half_step
from .bill_lines import MEASURED, Resolved, Target, known_names, member_positions, on_basis, printed_quantities, resolve, target_of, targets
from .calc import Bill, Holidays, Line, calculate, plain
from .model import Tariff
from .quantities import PART_DAYS_NOTE
from .usage import IntervalUsage, SummaryUsage

# Currencies with no smaller unit (ISO 4217): amounts are printed in whole units.  Every other currency is taken to two decimals.
WHOLE_UNIT_CURRENCIES = frozenset({"BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF"})
METER_KWH = Decimal(1)                                # a meter other than the retailer's own may differ by this much ...
METER_SHARE = Decimal("0.02")                         # ... or by this share of the printed quantity, whichever is more
HUNDRED = Decimal(100)
ZERO = Decimal(0)
PRINTED_RULE = ("A printed amount counts as reproduced when the recomputed one is within one cent per line (rounding), plus what rounding of the "
                "printed quantity can hide: half of its last printed decimal place, times the rate. A discount is allowed its share of the same "
                "for the lines it is taken from. A printed rate must be the price list's rate rounded or cut to the decimals printed. Nothing counts "
                "as reproduced without the bill's total.")
METER_RULE = ("With meter data the amounts are shown for information; what is judged is each printed quantity against the kWh the meter data "
              "puts in that line's time window: within 1 kWh or 2 per cent, which leaves room for a meter that is not the retailer's own.")
CONDITIONAL = ("is a conditional discount: the calculator shows such discounts and never applies them. If this bill applied it, mark the printed "
               "line \"outside\": true, so that it is taken as printed")


@dataclass(frozen=True)
class _Context:
    figures: Figures
    known: Tuple[Target, ...]
    bill: Bill
    include_tax: bool                                # how the bill prints its lines
    step: Decimal                                    # the smallest amount the currency is billed in
    half_steps: Mapping[str, Decimal]                # per quantity key: half of the last decimal place printed
    metered: bool                                    # the quantities come from meter data, not from the bill


def _value(number: Optional[Decimal]) -> Decimal:
    """A printed figure, or zero where the bill prints none.  A printed zero keeps the decimals it was printed with."""
    return ZERO if number is None else number


def _shown(value: Decimal, step: Decimal) -> str:
    rounded = value.quantize(step, rounding=ROUND_HALF_UP)
    return str(rounded if rounded else abs(rounded))


def _allowed(value: Decimal, step: Decimal) -> Decimal:
    return value.quantize(step, rounding=ROUND_CEILING)


def _amount(line: Line, with_tax: bool) -> Decimal:
    return on_basis(line.amount, line.taxable, line.tax_included, line.tax_rate, with_tax)


def _slack(line: Line, ctx: _Context, with_tax: bool) -> Decimal:
    """How far the rounding of printed quantities can move a recomputed line.

    A discount is a share of other lines, so it moves with them: by its share of each line's own rounding (a
    retailer takes the percentage of the rounded lines it printed) and of what those lines' quantities can hide.
    """
    if ctx.metered:
        return ZERO
    if line.kind == "discount":
        base = [other for other in ctx.bill.lines if other.tariff_id == line.tariff_id and other.kind != "discount" and other.discountable and other.amount > 0]
        return abs(line.rate) * sum((ctx.step + _slack(other, ctx, with_tax) for other in base), ZERO)
    if line.kind not in MEASURED:
        return ZERO
    target = target_of(line, ctx.known)
    hidden = ctx.half_steps.get(target.key if target else "", max(ctx.half_steps.values(), default=ZERO))
    per_unit = abs(_amount(line, with_tax) / line.quantity) if line.quantity else abs(line.rate)
    return per_unit * hidden


def _amount_row(line: PrintedLine, members: Sequence[Line], ctx: _Context) -> Dict[str, Any]:
    computed = sum((_amount(member, ctx.include_tax) for member in members), ZERO)
    difference = _shown(computed - _value(line.amount), ctx.step)
    row: Dict[str, Any] = {"computed": _shown(computed, ctx.step), "printed": str(line.amount), "difference": difference}
    if not ctx.metered:
        allowed = _allowed(ctx.step * len(members) + sum((_slack(member, ctx, ctx.include_tax) for member in members), ZERO), ctx.step)
        row.update(allowed=str(allowed), ok=abs(Decimal(difference)) <= allowed)
    return row


def _rate_row(line: PrintedLine, target: Target, include_tax: bool) -> Dict[str, Any]:
    """The price list's rate must be the printed one once rounded, or cut off, at the decimals printed."""
    listed, printed = on_basis(_value(target.rate), target.taxable, target.tax_included, target.tax_rate, include_tax), _value(line.rate)
    hidden = half_step(printed)
    return {"price_list": plain(listed), "printed": str(line.rate), "ok": -hidden <= listed - printed < 2 * hidden}


def _quantity_row(line: PrintedLine, member: Line, ctx: _Context) -> Dict[str, Any]:
    printed = _value(line.quantity)
    difference = member.quantity - printed
    measured = ctx.metered and member.kind in MEASURED
    allowed = max(METER_KWH, METER_SHARE * printed) if measured else half_step(printed)
    row: Dict[str, Any] = {"computed": plain(member.quantity), "printed": str(line.quantity), "difference": plain(difference), "ok": abs(difference) <= allowed}
    if measured:
        row["percent"] = f"{difference / printed * HUNDRED:.1f}" if printed else None
    return row


def _arithmetic_row(line: PrintedLine, target: Target, step: Decimal) -> Dict[str, Any]:
    """The bill's own check on a line: its quantity times its rate is its amount."""
    quantity, rate, amount = _value(line.quantity), _value(line.rate), abs(_value(line.amount))
    product = quantity * rate * target.multiplier
    hidden = ZERO if target.kind == "fixed" else half_step(quantity)          # days and months are counted, not rounded
    allowed = _allowed(step + (rate * hidden + quantity * 2 * half_step(rate)) * target.multiplier, step)
    difference = _shown(product - amount, step)
    return {"quantity_times_rate": _shown(product, step), "printed": str(amount), "difference": difference, "ok": abs(Decimal(difference)) <= allowed}


def _line_row(resolved: Resolved, ctx: Optional[_Context], include_tax: bool) -> Dict[str, Any]:
    line, matched, _ = resolved
    members = [ctx.bill.lines[position] for position in member_positions(matched, ctx.bill.lines)] if ctx else []
    row: Dict[str, Any] = {"printed": line.name, "price_list_lines": [member.name for member in members] if ctx else [target.name for target in matched]}
    single = matched[0] if len(matched) == 1 else None
    if ctx and line.amount is not None and members:
        row["amount"] = _amount_row(line, members, ctx)
    if single and line.rate is not None and single.rate is not None:
        row["rate"] = _rate_row(line, single, include_tax)
    if ctx and single and line.quantity is not None and len(members) == 1:
        row["quantity"] = _quantity_row(line, members[0], ctx)
    if ctx and single and single.rate is not None and single.kind in ("fixed", "energy") and None not in (line.amount, line.quantity, line.rate):
        row["arithmetic"] = _arithmetic_row(line, single, ctx.step)
    return row


def _row_problems(row: Mapping[str, Any], line: PrintedLine, metered: bool) -> List[str]:
    found: List[str] = []
    if not row.get("arithmetic", {}).get("ok", True):
        found.append(f"{line.name}: the bill's own arithmetic does not hold as written: {line.quantity} x {line.rate} = "
                     f"{row['arithmetic']['quantity_times_rate']}, printed {line.amount}; check the three figures against the bill")
    if not row.get("rate", {}).get("ok", True):
        found.append(f"{line.name}: the bill prints the rate {line.rate}, the price list has {row['rate']['price_list']}")
    if not row.get("quantity", {}).get("ok", True):
        found.append(f"{line.name}: the bill prints the quantity {line.quantity}, the {'meter data gives' if metered else 'price list gives'} {row['quantity']['computed']}")
    if not row.get("amount", {}).get("ok", True):
        amount = row["amount"]
        found.append(f"{line.name}: recomputed {amount['computed']}, printed {amount['printed']} (difference {amount['difference']}, allowed {amount['allowed']})")
    return found


def _not_computed(resolved: Sequence[Resolved], known: Sequence[Target], bill: Optional[Bill]) -> List[Dict[str, Any]]:
    """Printed lines that nothing recomputed stands for, each with the reason."""
    found: List[Dict[str, Any]] = []
    for line, matched, unknown in resolved:
        if unknown:
            why = f"no line of the price list is called {', '.join(unknown)}; its lines are: {known_names(known)}"
        elif bill is None or member_positions(matched, bill.lines):
            continue
        elif any(target.conditional for target in matched):
            why = f"{line.name} {CONDITIONAL}"
        else:
            why = "the price list has this charge, but nothing was computed for it: no quantity was given for it"
        found.append({"name": line.name, "amount": None if line.amount is None else str(line.amount), "why": why})
    return found


def _uncovered(resolved: Sequence[Resolved], ctx: _Context) -> List[Line]:
    """Recomputed lines with an amount that no printed line stands for; a line claimed twice is an error in the figures."""
    claimed: Dict[int, str] = {}
    for line, matched, _ in resolved:
        for position in member_positions(matched, ctx.bill.lines):
            if position in claimed:
                raise FiguresError(f"the price list's line '{ctx.bill.lines[position].name}' is claimed twice, by '{claimed[position]}' and '{line.name}': "
                                   "each line of the price list answers to one printed line")
            claimed[position] = line.name
    return [line for position, line in enumerate(ctx.bill.lines) if position not in claimed and Decimal(_shown(_amount(line, ctx.include_tax), ctx.step))]


def _printed_totals(figures: Figures, tax_name: str) -> List[Tuple[str, Decimal, bool]]:
    given = (("including", figures.total_inc_tax, True), ("excluding", figures.total_ex_tax, False))
    return [(f"{word} {tax_name}", total, with_tax) for word, total, with_tax in given if total is not None]


def _total_rows(ctx: _Context) -> List[Dict[str, Any]]:
    """The recomputed total, with the lines outside the price list added as printed, beside each total the bill prints."""
    bill, figures = ctx.bill, ctx.figures
    tax_rate = bill.tariffs[0].tax_rate
    rows: List[Dict[str, Any]] = []
    for which, printed, with_tax in _printed_totals(figures, bill.tax_name):
        outside = sum((on_basis(_value(line.amount), line.taxable, ctx.include_tax, tax_rate, with_tax) for line in figures.lines if line.outside), ZERO)
        computed = (bill.total_inc_tax if with_tax else bill.total_ex_tax) + outside
        difference = _shown(computed - printed, ctx.step)
        row: Dict[str, Any] = {"which": which, "computed": _shown(computed, ctx.step), "printed": str(printed), "difference": difference}
        if not ctx.metered:
            allowed = _allowed(ctx.step * (len(bill.lines) + 1) + sum((_slack(line, ctx, with_tax) for line in bill.lines), ZERO), ctx.step)
            row.update(allowed=str(allowed), ok=abs(Decimal(difference)) <= allowed)
        rows.append(row)
    return rows


def _adds_up(resolved: Sequence[Resolved], ctx: _Context) -> Tuple[Optional[bool], List[str]]:
    """The bill's own check on itself: its printed lines add up to its printed total."""
    figures = ctx.figures
    totals = _printed_totals(figures, ctx.bill.tax_name)
    if not totals or not figures.lines or any(line.amount is None for line in figures.lines):
        return None, []
    from_price_list = iter([any(target.taxable for target in matched) if matched else True for _, matched, _ in resolved])
    taxed = [line.taxable if line.outside else next(from_price_list) for line in figures.lines]
    tax_rate = ctx.bill.tariffs[0].tax_rate
    problems: List[str] = []
    room = ctx.step * (len(figures.lines) + 1)

    def added(printed_with_tax: bool, with_tax: bool) -> Decimal:
        return sum((on_basis(_value(line.amount), taxable, printed_with_tax, tax_rate, with_tax) for line, taxable in zip(figures.lines, taxed)), ZERO)

    for which, printed, with_tax in totals:
        if abs(added(ctx.include_tax, with_tax) - printed) <= room:
            continue
        if abs(added(not ctx.include_tax, with_tax) - printed) <= room:
            problems.append(f"the printed lines add up to the printed total {which} ({printed}) only when they are read as "
                            f"{'excluding' if ctx.include_tax else 'including'} {ctx.bill.tax_name}: \"amounts_include_tax\" looks the wrong way round")
        else:
            problems.append(f"the printed lines add up to {_shown(added(ctx.include_tax, with_tax), ctx.step)}, but the printed total {which} is {printed}: "
                            "a line of the bill is missing from the figures, or a figure was misread")
    return not problems, problems


def _line_hints(rows: Sequence[Mapping[str, Any]], resolved: Sequence[Resolved], ctx: _Context) -> List[str]:
    hints: List[str] = []
    tax_rate, tax_name = ctx.bill.tariffs[0].tax_rate, ctx.bill.tax_name
    for row, (line, matched, _) in zip(rows, resolved):
        rate, amount, quantity = row.get("rate", {}), row.get("amount", {}), row.get("quantity", {})
        if not rate.get("ok", True) and line.rate is not None:
            listed, room = Decimal(rate["price_list"]), 2 * half_step(line.rate)
            if abs(listed * (1 + tax_rate) - line.rate) <= room or abs(listed / (1 + tax_rate) - line.rate) <= room:
                hints.append(f"some printed rates are the price list's with {tax_name} added or taken off: check \"amounts_include_tax\" in the figures "
                             "against how the bill prints its rates, and \"tax\" in the price list")
        if not amount.get("ok", True) and Decimal(amount["computed"]) and Decimal(amount["computed"]) == -_value(line.amount):
            hints.append(f"{line.name}: the recomputed amount is the printed one with the opposite sign: a credit is written as a negative amount")
        if not quantity.get("ok", True) and matched and matched[0].kind == "fixed":
            hints.append(f"the period given covers {ctx.bill.days} days: check the bill's dates (the end is the last day billed, not the day after)")
    return list(dict.fromkeys(hints))


def _total_hints(total_rows: Sequence[Mapping[str, Any]], uncovered: Sequence[Line], not_computed: Sequence[Mapping[str, Any]], ctx: _Context) -> List[str]:
    """A total that is off by exactly one line says which line to look at."""
    hints: List[str] = []
    for row, (_, _, with_tax) in zip(total_rows, _printed_totals(ctx.figures, ctx.bill.tax_name)):
        if row.get("ok", True):
            continue
        gap = Decimal(row["difference"])
        for line in uncovered:
            if abs(_amount(line, with_tax) - gap) <= ctx.step:
                hints.append(f"the total differs by '{line.name}' ({_shown(_amount(line, with_tax), ctx.step)}), which the price list has and the bill does not print")
        for entry in not_computed:
            if entry["amount"] is not None and abs(Decimal(entry["amount"]) + gap) <= ctx.step:
                hints.append(f"the total differs by the printed line '{entry['name']}' ({entry['amount']}), which nothing recomputed accounts for: if it is "
                             "not part of the price list (a concession, a fee), mark it \"outside\": true")
    return list(dict.fromkeys(hints))


def _rates_only(resolved: Sequence[Resolved], known: Sequence[Target], include_tax: bool) -> Dict[str, Any]:
    """A plan confirmation: rates to compare and nothing to recompute."""
    rows = [_line_row(item, None, include_tax) for item in resolved]
    missing = _not_computed(resolved, known, None)
    problems = [problem for row, (line, _, _) in zip(rows, resolved) for problem in _row_problems(row, line, False)]
    problems += [f"{entry['name']}: {entry['why']}" for entry in missing]
    compared = [row["rate"]["ok"] for row in rows if "rate" in row]
    return {"basis": "rates only", "rates_match": all(compared) and not missing if compared else None,
            "summary": "Every printed rate is the price list's rate." if compared and not problems else
                       "The printed rates are NOT all the price list's: " + "; ".join(problems[:3]) if problems else "No printed rate could be compared.",
            "problems": problems, "lines": rows, "printed_lines_not_computed": missing,
            "note": "Rates were compared; no bill was recomputed, because the figures hold no amount and no total. A price list is proven only by a bill."}


def _computed(figures: Figures, tariffs: Sequence[Tariff], quantities: Mapping[str, Decimal], usage: Optional[IntervalUsage], **options: Any) -> Bill:
    """The bill for the printed period: from the printed quantities, or from the meter data that falls in it."""
    if figures.start is None or figures.end is None:
        raise FiguresError("period: a bill is recomputed for its own dates")
    if usage is None:
        printed = SummaryUsage(start=figures.start, end=figures.end, quantities={key: float(value) for key, value in quantities.items()},
                               label="quantities printed on the bill")
        return calculate(tariffs, printed, **options)
    kept = tuple(interval for interval in usage.intervals if figures.start <= interval.start.date() <= figures.end)
    if not kept:
        raise FiguresError(f"the meter data holds nothing between {figures.start} and {figures.end}")
    return calculate(tariffs, replace(usage, intervals=kept), **options)


def _summary(metered: bool, verdict: bool, problems: Sequence[str], has_total: bool) -> str:
    count = f"{len(problems)} thing{'s' if len(problems) > 1 else ''} disagree{'' if len(problems) > 1 else 's'}"
    if metered and verdict:
        fits = "The meter data, placed in the price list's time windows, gives the quantities the bill prints."
        return f"{fits} Apart from that, {count}. First: {problems[0]}" if problems else fits
    if metered:
        nothing = "No printed usage quantity could be compared: give the kWh printed on the bill's usage lines."
        return "The meter data does NOT give the quantities the bill prints. " + (f"{count[0].upper()}{count[1:]}. First: {problems[0]}" if problems else nothing)
    if problems:
        return f"The price list does NOT reproduce this bill: {count}. First: {problems[0]}"
    if not has_total:
        return "Nothing printed contradicts the price list, but nothing is proven without the bill's total: add total_inc_tax or total_ex_tax to the figures."
    return "The price list reproduces this bill: every printed rate, quantity and amount, and the total, within the allowances shown."


def check_bill(figures: Figures, tariffs: Sequence[Tariff], holidays: Optional[Mapping[str, Holidays]] = None, usage: Optional[IntervalUsage] = None,
               power_factor: Optional[float] = None, allow_unmodelled: bool = False, clock_test: bool = False) -> Dict[str, Any]:
    """Everything the bill prints beside what the price lists give: from the bill's own quantities, or from meter data when `usage` is given."""
    if not tariffs:
        raise FiguresError("no price list was given to set beside the bill")
    known = targets(tariffs)
    resolved = [resolve(line, known) for line in figures.lines if not line.outside]
    include_tax = bool(figures.amounts_include_tax)
    if figures.rates_only:
        return _rates_only(resolved, known, include_tax)
    quantities = printed_quantities(figures, resolved)
    options = {"holidays": holidays, "power_factor": power_factor, "allow_unmodelled": allow_unmodelled}
    bill = _computed(figures, tariffs, quantities, usage, **options)
    metered = usage is not None
    ctx = _Context(figures=figures, known=known, bill=bill, include_tax=include_tax, step=Decimal(1) if bill.currency in WHOLE_UNIT_CURRENCIES else Decimal("0.01"),
                   half_steps={key: half_step(value) for key, value in quantities.items()}, metered=metered)
    rows = [_line_row(item, ctx, include_tax) for item in resolved]
    uncovered, missing, total_rows = _uncovered(resolved, ctx), _not_computed(resolved, known, bill), _total_rows(ctx)
    adds_up, problems = _adds_up(resolved, ctx)
    problems += [problem for row, (line, _, _) in zip(rows, resolved) for problem in _row_problems(row, line, metered)]
    problems += [f"{entry['name']}: printed on the bill, and nothing recomputed stands for it: {entry['why']}" for entry in missing]
    if not metered:
        problems += [f"'{line.name}' ({_shown(_amount(line, include_tax), ctx.step)}) is in the price list and not on the bill" for line in uncovered]
        problems += [f"the total {row['which']}: recomputed {row['computed']}, printed {row['printed']} (difference {row['difference']}, allowed {row['allowed']})"
                     for row in total_rows if not row["ok"]]
    compared = [row["rate"]["ok"] for row in rows if "rate" in row]
    result: Dict[str, Any] = {"basis": "meter data" if metered else "the bill's own quantities"}
    if metered:
        result.update(_meter_verdict(rows, resolved, ctx, problems))
    else:
        result["reproduced"] = not problems and bool(total_rows)
    verdict = bool(result.get("windows_fit") or result.get("reproduced"))
    result.update({
        "rates_match": all(compared) if compared else None, "bill_adds_up": adds_up,
        "summary": _summary(metered, verdict, problems, bool(total_rows)), "problems": problems,
        "hints": _line_hints(rows, resolved, ctx) + _total_hints(total_rows, uncovered, missing, ctx),
        "lines": rows, "totals": total_rows,
        "price_list_lines_not_on_the_bill": [{"tariff_id": line.tariff_id, "name": line.name, "amount": _shown(_amount(line, include_tax), ctx.step)} for line in uncovered],
        "printed_lines_not_computed": missing,
        "taken_as_printed": [{"name": line.name, "amount": str(line.amount)} for line in figures.lines if line.outside],
        "rule": METER_RULE if metered else PRINTED_RULE, "warnings": list(bill.warnings),
    })
    if metered and clock_test:
        result["clock_test"] = run_clock_test(figures, tariffs, replace(usage, intervals=_period_intervals(usage, figures)), resolved, **options)
    result["computed_bill"] = bill.to_dict()
    return result


def _period_intervals(usage: IntervalUsage, figures: Figures) -> Tuple[Any, ...]:
    return tuple(interval for interval in usage.intervals if figures.start and figures.end and figures.start <= interval.start.date() <= figures.end)


def _meter_verdict(rows: Sequence[Mapping[str, Any]], resolved: Sequence[Resolved], ctx: _Context, problems: List[str]) -> Dict[str, Any]:
    """Whether the meter data covers the bill's period and puts the printed kWh in each line's time window."""
    figures, bill = ctx.figures, ctx.bill
    days = (figures.end - figures.start).days + 1 if figures.start and figures.end else 0
    covered = bill.days == days and not any(PART_DAYS_NOTE in warning for warning in bill.warnings)
    if not covered:
        problems.insert(0, f"the meter data does not cover the whole bill: {bill.days} of its {days} days, or with intervals missing; "
                           "the quantities cannot be compared fairly")
    measured = [row["quantity"]["ok"] for row, (_, matched, _) in zip(rows, resolved) if "quantity" in row and matched[0].kind in MEASURED]
    return {"windows_fit": covered and bool(measured) and all(measured), "data_covers_the_period": covered}
