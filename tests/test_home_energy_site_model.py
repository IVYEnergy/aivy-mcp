"""Home energy: what the device does on a set of Aivy settings."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from aivy_mcp.home_energy.site_model import SiteFacts, Window, daily_windows, rule_slots, simulate

FACTS = SiteFacts(capacity_kwh=40.0, max_kw=10.0, round_trip=1.0, export_limit_kw=9.5, forced_floor_pct=30.0, self_use_floor_pct=5.0)
DAY = datetime(2026, 11, 24)


def half_hours(first: datetime, count: int) -> list:
    return [first + timedelta(minutes=30 * i) for i in range(count)]


def test_left_alone_the_battery_stores_spare_solar_and_covers_the_home():
    flows = simulate(half_hours(DAY, 4), 0.5, load_kw=[1.0, 1.0, 1.0, 1.0], solar_kw=[5.0, 5.0, 0.0, 0.0], facts=FACTS,
                     windows=(), soc_start_kwh=20.0)
    assert flows.charge_kw[:2] == (4.0, 4.0) and flows.discharge_kw[2:] == (1.0, 1.0)
    assert flows.import_kw == (0.0, 0.0, 0.0, 0.0) and flows.export_kw == (0.0, 0.0, 0.0, 0.0)
    assert flows.soc_kwh == (22.0, 24.0, 23.5, 23.0)


def test_a_charge_window_buys_what_the_sun_does_not_give_and_stops_at_its_level():
    window = Window("charge", DAY, DAY + timedelta(hours=2), power_kw=10.0, soc_pct=80.0)
    flows = simulate(half_hours(DAY, 4), 0.5, load_kw=[1.0] * 4, solar_kw=[2.0] * 4, facts=FACTS, windows=(window,), soc_start_kwh=20.0)
    assert flows.charge_kw[0] == 10.0 and flows.import_kw[0] == pytest.approx(9.0)
    assert flows.soc_kwh[2] == pytest.approx(32.0), "80% of 40 kWh"
    assert flows.import_kw[3] == 0.0, "nothing more is bought once the level is reached"
    assert flows.charge_kw[3] == pytest.approx(1.0), "spare solar still goes in"


def test_a_discharge_window_sells_down_to_the_higher_of_its_level_and_the_platform_floor():
    window = Window("discharge", DAY, DAY + timedelta(hours=3), power_kw=10.0, soc_pct=10.0)
    flows = simulate(half_hours(DAY, 8), 0.5, load_kw=[0.5] * 8, solar_kw=[0.0] * 8, facts=FACTS, windows=(window,), soc_start_kwh=40.0)
    assert flows.export_kw[0] == pytest.approx(9.5), "10 kW out, half a kilowatt used at home"
    forced = [kw for kw in flows.discharge_kw if kw > 1.0]
    assert sum(forced) * 0.5 == pytest.approx(40.0 * 0.70, rel=0.01), "stopped by the 30% floor, not by the 10% asked for"
    assert flows.discharge_kw[-1] == pytest.approx(0.5), "afterwards it only covers the home"


def test_the_export_limit_holds_the_battery_back():
    window = Window("discharge", DAY, DAY + timedelta(hours=1), power_kw=10.0, soc_pct=30.0)
    flows = simulate(half_hours(DAY, 2), 0.5, load_kw=[0.2, 0.2], solar_kw=[3.0, 3.0], facts=FACTS, windows=(window,), soc_start_kwh=40.0)
    assert flows.export_kw == (9.5, 9.5) and flows.discharge_kw[0] == pytest.approx(6.7)


def test_losses_are_taken_on_the_way_in_and_on_the_way_out():
    lossy = SiteFacts(capacity_kwh=40.0, max_kw=10.0, round_trip=0.81, export_limit_kw=None, forced_floor_pct=0.0, self_use_floor_pct=0.0)
    flows = simulate(half_hours(DAY, 2), 0.5, load_kw=[0.0, 9.0], solar_kw=[10.0, 0.0], facts=lossy, windows=(), soc_start_kwh=0.0)
    assert flows.soc_kwh[0] == pytest.approx(4.5) and flows.discharge_kw[1] == pytest.approx(4.5 * 0.9 / 0.5)


def test_time_slots_repeat_daily_and_run_late_by_the_platform_lag():
    slots = [{"type": "charge", "start": "11:30", "end": "13:50", "power": 10000, "target_soc": 100},
             {"type": "discharge", "start": "22:00", "end": "01:00", "power": 5000, "stop_soc": 40},
             {"type": "hold", "start": "02:00", "end": "03:00"}]
    windows = daily_windows(slots, date(2026, 11, 24), days=2, lag_minutes=10)
    charges = [w for w in windows if w.kind == "charge" and w.start.date() == date(2026, 11, 24)]
    assert charges[0].start == datetime(2026, 11, 24, 11, 40) and charges[0].end == datetime(2026, 11, 24, 14, 0)
    over_midnight = [w for w in windows if w.kind == "discharge" and w.start.date() == date(2026, 11, 24)][0]
    assert over_midnight.end == datetime(2026, 11, 25, 1, 10) and over_midnight.power_kw == 5.0 and over_midnight.soc_pct == 40.0
    assert all(w.kind in ("charge", "discharge") for w in windows), "a hold is not replayed"


def test_a_strategy_of_fixed_daily_windows_reads_as_time_slots():
    rules = [{"when": [{"metric": "hour", "operator": "between", "low": 11.5, "high": 13.83}],
              "then": {"action": "charge", "power_w": 10000, "target_soc": 100}},
             {"when": [{"metric": "hour", "operator": "between", "low": 18.08, "high": 21.08}, {"metric": "soc", "operator": "above", "value": 30}],
              "then": {"action": "discharge", "power_w": 10000, "stop_soc": 30}}]
    assert rule_slots(rules) == [{"type": "charge", "start": "11:30", "end": "13:50", "power": 10000, "target_soc": 100},
                                 {"type": "discharge", "start": "18:05", "end": "21:05", "power": 10000, "stop_soc": 30}]


def test_rules_that_depend_on_prices_cannot_be_replayed():
    assert rule_slots([{"when": [{"metric": "export_price", "operator": "above", "value": 20}], "then": {"action": "discharge"}}]) is None
