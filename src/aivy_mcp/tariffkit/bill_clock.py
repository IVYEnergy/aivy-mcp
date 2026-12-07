"""Which clock a price list's time windows run on, settled by a bill and the meter data for its period.

A plan's hours ("peak 3pm to 9pm") mean different moments on the local clock, on the place's standard time
and on the national market's clock, and published plan data does not always say which is billed.  The bill
does: the kWh it prints for each window only come out of the meter data on the clock the retailer bills on.
Each candidate clock is tried, and the misfit against the printed kWh is reported for every one.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any, Dict, List, Sequence, Tuple

from .bill_figures import Figures, FiguresError
from .bill_lines import Resolved, member_positions
from .calc import calculate, plain
from .model import Tariff
from .usage import IntervalUsage

CLOCKS = ("local", "standard")
MARKET_CLOCKS = {"AU": "+10:00"}                     # the national market's clock: meter files are on it, and some plans are published on it
MIN_GAP_KWH = Decimal(1)                             # the best clock must beat the next by this much ...
MIN_GAP_SHARE = Decimal("0.01")                      # ... and by this share of the kWh printed ...
BEST_SHARE_OF_NEXT = Decimal("0.5")                  # ... and be no more than this share of the next one's misfit
FIT_KWH = Decimal(1)                                 # a clock fits only if it leaves no more than this between meter data and bill ...
FIT_SHARE = Decimal("0.02")                          # ... or this share of the kWh printed, whichever is more
ZERO = Decimal(0)
KWH_SHOWN = Decimal("0.001")


def _windowed(tariff: Tariff) -> bool:
    return any(when.spans for charge in tariff.charges for when in charge.when)


def _conclusion(rows: Sequence[Dict[str, Any]], written: Sequence[str], decisive: bool, fits: bool) -> str:
    best = rows[0]
    if not fits:
        return (f"No clock puts the meter data's kWh where the bill prints them: the nearest ({', '.join(best['clocks'])}) is still "
                f"{best['kwh_apart_from_the_bill']} kWh away. The hours of the windows are probably not the plan's hours, or the meter data is not this "
                "bill's. Establish the hours first; a clock cannot be chosen from this.")
    if len(rows) == 1:
        return ("Every clock puts the same kWh in each window for this place and period, so this bill cannot tell the clocks apart "
                "(no daylight saving in the period, or nothing used near the edges of the windows).")
    if not decisive:
        return (f"This bill does not tell the clocks apart clearly: the best fit ({', '.join(best['clocks'])}) is {best['kwh_apart_from_the_bill']} kWh "
                f"from the bill, the next ({', '.join(rows[1]['clocks'])}) {rows[1]['kwh_apart_from_the_bill']} kWh. A bill from a period with daylight "
                "saving, or with more use near the edges of the windows, would settle it.")
    if best["is_the_price_lists_own"]:
        return f"The bill's quantities fit the clock the price list is written on ({', '.join(written)})."
    return (f"The bill's quantities fit the clock {' = '.join(best['clocks'])} and not the one the price list is written on ({', '.join(written)}): "
            f"change \"clock\" in the price list to \"{best['clocks'][0]}\" and check again.")


def _scaled(measured: Sequence[Decimal], printed: Sequence[Tuple[Tuple[Any, ...], Decimal]]) -> Tuple[List[Decimal], Dict[str, Decimal]]:
    """The measured kWh resized, register by register, to the total the bill prints for that register.

    A meter that is not the retailer's own reads a little high or low throughout.  Which clock the hours are on
    shows in how a register's kWh are shared between its lines, not in their total, so the total is taken out.
    """
    sums: Dict[str, List[Decimal]] = {}
    for kwh, (matched, quantity) in zip(measured, printed):
        pair = sums.setdefault(matched[0].register, [ZERO, ZERO])
        pair[0], pair[1] = pair[0] + kwh, pair[1] + quantity
    ratios = {register: pair[0] / pair[1] for register, pair in sums.items() if pair[0] and pair[1]}
    return [kwh / ratios.get(matched[0].register, Decimal(1)) for kwh, (matched, _) in zip(measured, printed)], ratios


def clock_test(figures: Figures, tariffs: Sequence[Tariff], usage: IntervalUsage, resolved: Sequence[Resolved], **options: Any) -> Dict[str, Any]:
    """The misfit between the kWh the bill prints and the kWh the meter data puts in each window, on every candidate clock."""
    printed = [(matched, line.quantity) for line, matched, _ in resolved if line.quantity is not None and len(matched) == 1 and matched[0].kind == "energy"]
    written = sorted({tariff.clock for tariff in tariffs if _windowed(tariff)})
    if not printed or not written:
        raise FiguresError("the clock test needs a price list with time windows and the kWh printed on the bill's usage lines ('quantity' on those lines)")
    candidates = list(dict.fromkeys(written + list(CLOCKS) + [MARKET_CLOCKS[tariff.market] for tariff in tariffs if tariff.market in MARKET_CLOCKS]))
    fits: Dict[Tuple[Decimal, ...], List[str]] = {}
    for clock in candidates:
        bill = calculate([replace(tariff, clock=clock) if _windowed(tariff) else tariff for tariff in tariffs], usage, **options)
        measured = tuple(sum((bill.lines[position].quantity for position in member_positions(matched, bill.lines)), ZERO) for matched, _ in printed)
        fits.setdefault(measured, []).append(clock)
    scored = []
    for measured, clocks in fits.items():
        resized, ratios = _scaled(measured, printed)
        scored.append((sum((abs(kwh - quantity) for kwh, (_, quantity) in zip(resized, printed)), ZERO), clocks, ratios))
    scored.sort(key=lambda entry: entry[0])
    rows = [{"clocks": clocks, "kwh_apart_from_the_bill": plain(misfit.quantize(KWH_SHOWN)), "is_the_price_lists_own": set(written) <= set(clocks)}
            for misfit, clocks, _ in scored]
    total = sum((quantity for _, quantity in printed), ZERO)
    fits_the_bill = scored[0][0] <= max(FIT_KWH, FIT_SHARE * total)
    apart = len(scored) > 1 and scored[1][0] - scored[0][0] >= max(MIN_GAP_KWH, MIN_GAP_SHARE * total) and scored[0][0] <= BEST_SHARE_OF_NEXT * scored[1][0]
    decisive = fits_the_bill and apart
    return {"written_in_the_price_list": written, "fits": rows, "decisive": decisive, "best": rows[0]["clocks"] if decisive else None,
            "conclusion": _conclusion(rows, written, decisive, fits_the_bill),
            "meter_against_bill": {register: f"{ratio:.3f}" for register, ratio in sorted(scored[0][2].items())},
            "how": "each clock was tried on every price list that has time windows; for each register (usage, exports) the kWh the meter data puts in the "
                   "printed lines were resized to the bill's total for that register, then set beside the kWh printed line by line. 'meter_against_bill' is "
                   "that total as metered over the total as billed, on the best clock: a meter other than the retailer's reads a little high or low. "
                   "A clock is named only if it leaves no more than 1 kWh, or 2 per cent of the kWh printed, between meter data and bill. The test "
                   "takes the meter file's own clock (--clock) as stated correctly: a file read on the wrong clock looks the same as a plan billed on "
                   "another one. Price lists stacked on one bill are all put on the same candidate clock"}
