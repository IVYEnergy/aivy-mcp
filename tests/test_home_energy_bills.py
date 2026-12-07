"""Home energy: a tariff read from a bill is proven by recomputing that bill."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from aivy_mcp.home_energy import bills, history
from home_energy_samples import HOME_TARIFF, ZONE

# October 2026, 30 days, on HOME_TARIFF (rates before GST): 45 + 50 + 0 + 45 - 12 - 15 = 113, GST 14 on the charges.
BILL = {
    "period": {"start": "2026-10-01", "end": "2026-10-30"}, "amounts_include_tax": False,
    "total_ex_tax": "113.00", "total_inc_tax": "127.00",
    "lines": [
        {"name": "Supply charge", "quantity": 30, "rate": "1.5000", "amount": "45.00"},
        {"name": "Peak", "quantity": "100.000", "rate": "0.5000", "amount": "50.00"},
        {"name": "Free", "quantity": "200.000", "rate": "0.0000", "amount": "0.00"},
        {"name": "Other", "quantity": "150.000", "rate": "0.3000", "amount": "45.00"},
        {"name": "Feed-in evening", "quantity": "80.000", "rate": "0.1500", "amount": "-12.00"},
        {"name": "Feed-in other", "quantity": "300.000", "rate": "0.0500", "amount": "-15.00"},
    ],
}


def changed_charge(name: str, **changes) -> dict:
    return {**HOME_TARIFF, "charges": [{**charge, **changes} if charge["name"] == name else charge for charge in HOME_TARIFF["charges"]]}


def test_a_tariff_read_right_reproduces_its_bill_and_is_ready_for_a_plan():
    result = bills.check(HOME_TARIFF, BILL)
    assert result["reproduced"] is True and result["proven_by_the_bill"] is True
    assert result["untested_charges"] == [] and result["proof"] == "the bill reproduces and has a line for every charge of the tariff"
    assert result["ready_for_planning"] is True and result["still_needed"] == []
    assert "reproduces this bill" in result["summary"]
    assert "computed_bill" not in result, "the recomputed bill is long and adds nothing the lines do not say"


def test_a_misread_rate_is_named_and_nothing_is_proven():
    result = bills.check(changed_charge("Peak", rate=0.55), BILL)
    assert result["reproduced"] is False and result["proven_by_the_bill"] is False
    assert any("Peak" in problem for problem in result["problems"])
    assert result["ready_for_planning"] is False


def test_figures_keep_the_decimals_they_were_printed_with():
    text = bills.figures_text(BILL)
    assert '"quantity": 100.000' in text and '"rate": 0.5000' in text and '"total_inc_tax": 127.00' in text
    assert '"quantity": 30' in text, "a plain number is passed through as it is"
    assert bills.figures_text('{"lines": []}') == '{"lines": []}', "JSON text is taken as given"


@pytest.mark.parametrize("figure", ["about 100", "100 kWh", "1e3", ""])
def test_a_figure_that_is_not_a_printed_number_is_refused(figure):
    broken = {**BILL, "lines": [{**BILL["lines"][1], "quantity": figure}, *BILL["lines"][2:]]}
    with pytest.raises(ValueError) as refusal:
        bills.check(HOME_TARIFF, broken)
    assert "as printed" in str(refusal.value)


def test_details_that_identify_the_customer_have_no_place_in_the_figures():
    with pytest.raises(ValueError) as refusal:
        bills.check(HOME_TARIFF, {**BILL, "account_number": "12345678", "nmi": "20012345678"})
    assert "account_number" in str(refusal.value) and "not understood" in str(refusal.value)


def test_a_business_tariff_is_not_checked_here():
    with pytest.raises(ValueError) as refusal:
        bills.check({**HOME_TARIFF, "customer_class": "ci"}, BILL)
    assert "household" in str(refusal.value)


def test_a_bill_proves_rates_but_not_hours_it_does_not_print():
    unknown = {**HOME_TARIFF, "charges": [
        {key: value for key, value in charge.items() if key not in ("when", "otherwise")} | {"hours_unknown": True}
        if charge["name"] in ("Peak", "Free", "Other") else charge for charge in HOME_TARIFF["charges"]]}
    result = bills.check(unknown, BILL)
    assert result["reproduced"] is True
    assert result["ready_for_planning"] is False
    assert any("hours" in item and "Peak" in item for item in result["still_needed"])


def test_parts_of_a_tariff_that_are_not_captured_stop_a_plan_not_the_check():
    result = bills.check({**HOME_TARIFF, "unmodelled": ["the rate above 50 kWh a day in the free hours is not printed"]}, BILL)
    assert result["reproduced"] is True and result["ready_for_planning"] is False
    assert any("50 kWh" in item for item in result["still_needed"])


def test_a_plan_confirmation_compares_rates_and_proves_nothing():
    rates = {"amounts_include_tax": False, "lines": [{"name": line["name"], "rate": line["rate"]} for line in BILL["lines"]]}
    result = bills.check(HOME_TARIFF, rates)
    assert result["basis"] == "rates only" and result["rates_match"] is True
    assert result["proven_by_the_bill"] is False and result["ready_for_planning"] is True
    assert "no bill" in result["note"].lower()


# ── the hours and the clock, tested with what the site measured ──

def site_readings(first: datetime, days: int, peak_from: int = 15) -> list:
    """Three flat levels of grid import: 2 kW in the six dear hours, 0.2 kW otherwise; nothing exported."""
    rows = []
    for index in range(days * 288):
        start = first + timedelta(minutes=5 * index)
        bought = 2.0 if peak_from <= start.hour < peak_from + 6 else 0.2
        rows.append(history.Reading(start, 0.0, bought, 0.0, bought, 0.0, 50.0))
    return rows


# Three days: peak 6 h x 2 kW = 12 kWh a day, free 3 h x 0.2 = 0.6, other 15 h x 0.2 = 3.0.
SHORT_BILL = {
    "period": {"start": "2026-11-20", "end": "2026-11-22"}, "amounts_include_tax": False, "total_ex_tax": "25.20",
    "lines": [
        {"name": "Supply charge", "quantity": 3, "rate": "1.5000", "amount": "4.50"},
        {"name": "Peak", "quantity": "36.000", "rate": "0.5000", "amount": "18.00"},
        {"name": "Free", "quantity": "1.800", "rate": "0.0000", "amount": "0.00"},
        {"name": "Other", "quantity": "9.000", "rate": "0.3000", "amount": "2.70"},
    ],
}


def test_site_history_confirms_hours_that_match_the_bill():
    usage = history.meter(site_readings(datetime(2026, 11, 20), 3), ZONE)
    result = bills.check(HOME_TARIFF, SHORT_BILL, usage=usage)
    assert result["reproduced"] is True
    assert result["hours_test"]["windows_fit"] is True and result["hours_test"]["data_covers_the_period"] is True


def test_site_history_exposes_hours_that_do_not_match_the_bill():
    usage = history.meter(site_readings(datetime(2026, 11, 20), 3, peak_from=17), ZONE)
    result = bills.check(HOME_TARIFF, SHORT_BILL, usage=usage)
    assert result["reproduced"] is True, "the rates are still proven by the bill's own quantities"
    assert result["hours_test"]["windows_fit"] is False
    assert any("Peak" in problem for problem in result["hours_test"]["problems"])


def test_history_that_misses_part_of_the_bill_period_cannot_test_the_hours():
    usage = history.meter(site_readings(datetime(2026, 11, 21), 2), ZONE)
    result = bills.check(HOME_TARIFF, SHORT_BILL, usage=usage)
    assert result["hours_test"]["windows_fit"] is False and result["hours_test"]["data_covers_the_period"] is False


# ── what a bill really proves ──

def test_a_bill_that_shows_only_the_supply_charge_proves_no_usage_rate():
    """Every rate of the tariff could be wrong and this bill would still come out: it is consistent with it, not proof of it."""
    wild = {**HOME_TARIFF, "charges": [{**charge, "rate": 5.0} if charge["name"] in ("Peak", "Feed-in evening") else charge
                                       for charge in HOME_TARIFF["charges"]]}
    supply_only = {"period": BILL["period"], "amounts_include_tax": False, "total_ex_tax": "45.00", "lines": [BILL["lines"][0]]}
    result = bills.check(wild, supply_only)
    assert result["reproduced"] is True, "nothing printed contradicts the tariff"
    assert result["proven_by_the_bill"] is False and "proves no usage rate" in result["proof"]
    assert set(result["untested_charges"]) == {"Peak", "Free", "Other", "Feed-in evening", "Feed-in other"}


def test_charges_the_bill_has_no_line_for_are_named_as_untested():
    result = bills.check(HOME_TARIFF, SHORT_BILL)
    assert result["proven_by_the_bill"] is True, "usage lines with energy on them were recomputed"
    assert result["untested_charges"] == ["Feed-in evening", "Feed-in other"]
    assert "It has no line for: Feed-in evening, Feed-in other" in result["proof"]


def test_a_subtotal_without_quantity_or_rate_tests_no_single_charge():
    lumped = {"period": SHORT_BILL["period"], "amounts_include_tax": False, "total_ex_tax": "25.20",
              "quantities": {"general.peak": "36.000", "general.shoulder": "1.800", "general.offpeak": "9.000"},
              "lines": [SHORT_BILL["lines"][0], {"name": "Usage charges", "charges": ["Peak", "Free", "Other"], "amount": "20.70"}]}
    result = bills.check(HOME_TARIFF, lumped)
    assert result["reproduced"] is True and result["proven_by_the_bill"] is False
    assert {"Peak", "Free", "Other"} <= set(result["untested_charges"])


def test_figures_far_too_large_to_be_a_bill_are_refused_before_any_work():
    with pytest.raises(ValueError) as long:
        bills.check(HOME_TARIFF, {**BILL, "lines": [BILL["lines"][1]] * 301})
    assert "300 lines" in str(long.value)
    with pytest.raises(ValueError) as huge:
        bills.check(HOME_TARIFF, '{"note": "' + "x" * 130_000 + '"}')
    assert "too long" in str(huge.value)
    with pytest.raises(ValueError) as deep:
        bills.check(HOME_TARIFF, "[" * 50_000 + "]" * 50_000)
    assert "nested too deeply" in str(deep.value) or "cannot be checked" in str(deep.value)
