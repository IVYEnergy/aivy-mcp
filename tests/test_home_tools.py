"""The household energy tools as an assistant calls them: bill first, then profile, plan and review."""
from __future__ import annotations

import asyncio
import json
import math
import re
import stat
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aivy_mcp import home_tools
from aivy_mcp.client import AivyError
from aivy_mcp.home_energy import bills, plans, profile, weather
from home_energy_samples import HOME_TARIFF, ZONE
from test_home_energy_bills import BILL

NOW = datetime(2026, 11, 23, 20, 10)
CLOCK = home_tools._now                                         # the real one; the tests below run on a fixed time
OFFSET = timedelta(hours=10, minutes=30)
SITE = {"id": "sungrow:1", "timezone": ZONE, "battery_capacity_kwh": 40.0, "max_power_w": 10000, "export_limit_w": 10000,
        "soc_floor_pct": 30.0, "soc_pct": 78.0, "energy_mode": "forced",
        "time_slots": [{"type": "charge", "start": "11:00", "end": "14:00", "power": 8534, "target_soc": 100},
                       {"type": "discharge", "start": "18:00", "end": "21:00", "power": 4267, "stop_soc": 20}]}


def sun(hour: float) -> float:
    return max(0.0, math.sin(math.pi * (hour - 6.0) / 12.0)) if 6.0 <= hour <= 18.0 else 0.0


def day_curve(day: str, peak_from: int = 17, bought_kw: tuple = (0.8, 0.4)) -> dict:
    """One local day of the history endpoint: a 9 kW array, a home that uses more in the evening, no battery movement."""
    start = datetime.fromisoformat(f"{day}T00:00:00+10:30")
    rows = [start + timedelta(minutes=5 * index) for index in range(288)]
    pv = [9000.0 * sun(row.hour + row.minute / 60.0) for row in rows]
    load = [1000.0 * (bought_kw[0] if peak_from <= row.hour < peak_from + 5 else bought_kw[1]) for row in rows]
    return {"id": "sungrow:1", "timezone": ZONE, "granularity_seconds": 300, "local_times": [row.isoformat() for row in rows],
            "series": {"pv": pv, "load": load, "battery": [0.0] * 288, "soc": [50.0] * 288,
                       "grid_import": [max(use - sun_w, 0.0) for use, sun_w in zip(load, pv)],
                       "grid_export": [max(sun_w - use, 0.0) for use, sun_w in zip(load, pv)]}}


class Platform:
    """Stands in for the Aivy API client; counts what it is asked."""

    def __init__(self, site: dict | None = SITE, strategy: dict | None = None, mode: dict | None = None, live: bool = True) -> None:
        self.site_facts, self.running, self.mode, self.live = site, strategy or {"status": "none"}, mode or {"energy_mode": "forced"}, live
        self.asked: list = []
        self.refused_days: dict = {}                             # day -> the error the platform answers with for it

    async def site(self, site_id: str) -> dict:
        self.asked.append(("site", site_id))
        if self.site_facts is None or site_id != "sungrow:1":
            raise AivyError("404: no such site for this key")
        return dict(self.site_facts) if isinstance(self.site_facts, dict) else self.site_facts

    async def status(self, site_id: str) -> dict:
        self.asked.append(("status", site_id))
        if not self.live:
            raise AivyError("502: the device did not answer")
        return {"id": site_id, "soc_pct": 78.0}

    async def strategy(self, site_id: str) -> dict:
        return dict(self.running)

    async def energy_mode(self, site_id: str) -> dict:
        return dict(self.mode)

    async def curve(self, site_id: str, range_: str = "1d", day: str | None = None) -> dict:
        self.asked.append(("curve", day))
        if day in self.refused_days:
            raise AivyError(self.refused_days[day])
        if day and day > NOW.date().isoformat():
            raise AivyError("400: that day has not happened")
        return day_curve(day or NOW.date().isoformat())


def sunlight(url: str) -> dict:
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    midnight = datetime(NOW.year, NOW.month, NOW.day, tzinfo=timezone.utc)
    first = midnight - timedelta(days=int(query["past_days"]))
    stamps = [first + timedelta(minutes=15 * (i + 1)) for i in range((int(query["past_days"]) + int(query["forecast_days"])) * 96)]
    local = [stamp - timedelta(minutes=15) + OFFSET for stamp in stamps]
    return {"minutely_15": {"time": [int(stamp.timestamp()) for stamp in stamps],
                            "global_tilted_irradiance": [1000.0 * sun(moment.hour + moment.minute / 60.0) for moment in local]}}


@pytest.fixture
def platform(tmp_path, monkeypatch):
    monkeypatch.setenv("AIVY_HOME", str(tmp_path))
    client = Platform()
    monkeypatch.setattr(home_tools, "_client", lambda: client)
    monkeypatch.setattr(home_tools, "_now", lambda zone: NOW)
    monkeypatch.setattr(weather, "fetch_json", sunlight)
    return client


def call(coroutine) -> dict:
    return json.loads(asyncio.run(coroutine))


def ready_home() -> None:
    profile.save(profile.changed(None, site_id="sungrow:1", tariff=HOME_TARIFF, tariff_confirmed_by_bill=True, latitude=-34.9, longitude=138.6))


# ── the guide ──

def guide_examples() -> tuple[dict, dict]:
    blocks = [json.loads(block) for block in re.findall(r"```json\n(.*?)```", home_tools.GUIDE, flags=re.S)]
    return next(block for block in blocks if "charges" in block), next(block for block in blocks if "lines" in block)


def test_the_guide_is_for_households_and_starts_with_the_bill():
    guide = asyncio.run(home_tools.get_home_energy_guide())
    assert guide == home_tools.GUIDE and guide.startswith("# Home energy guide")
    assert guide.index("latest electricity bill") < guide.index("plan_home_energy(")
    for word in ("kVA", "network tariff", "C&I", "small business", "loss factor"):
        assert word not in guide, f"'{word}' belongs to business tariffs, which this guide leaves out"
    for tool in ("check_bill", "find_retail_plan", "set_home_profile", "plan_home_energy", "set_energy_mode", "end_strategy"):
        assert tool in guide


def test_the_guide_s_own_example_reproduces_its_bill():
    tariff, bill = guide_examples()
    result = bills.check(tariff, bill)
    assert result["reproduced"] is True and result["ready_for_planning"] is True, result["problems"]


# ── check_bill ──

def test_a_bill_that_is_reproduced_becomes_the_home_s_confirmed_tariff(platform):
    reply = call(home_tools.check_bill(tariff=HOME_TARIFF, bill=BILL, site_id="sungrow:1"))
    assert reply["reproduced"] is True and reply["saved"] == {"saved": True, "as": "the tariff of sungrow:1, confirmed by this bill",
                                                                "charges_not_on_the_bill": []}
    kept = profile.load("sungrow:1")
    assert kept.tariff_confirmed_by_bill is True and kept.tariff["name"] == "Test TOU"
    assert ("site", "sungrow:1") in platform.asked, "the key must be able to see the site a tariff is saved for"


def test_a_reading_that_does_not_reproduce_is_not_saved(platform):
    wrong = {**HOME_TARIFF, "charges": [{**charge, "rate": 0.55} if charge["name"] == "Peak" else charge for charge in HOME_TARIFF["charges"]]}
    reply = call(home_tools.check_bill(tariff=wrong, bill=BILL, site_id="sungrow:1"))
    assert reply["reproduced"] is False and reply["saved"]["saved"] is False and "not reproduced" in reply["saved"]["why"]
    assert profile.load("sungrow:1") is None


def test_without_a_site_the_bill_is_only_checked(platform):
    reply = call(home_tools.check_bill(tariff=HOME_TARIFF, bill=BILL))
    assert reply["reproduced"] is True and "saved" not in reply and platform.asked == []


def test_a_plan_confirmation_is_compared_and_never_saved_as_proven(platform):
    rates = {"amounts_include_tax": False, "lines": [{"name": line["name"], "rate": line["rate"]} for line in BILL["lines"]]}
    reply = call(home_tools.check_bill(tariff=HOME_TARIFF, bill=rates, site_id="sungrow:1"))
    assert reply["rates_match"] is True and reply["saved"]["saved"] is False and "set_home_profile" in reply["saved"]["why"]
    assert profile.load("sungrow:1") is None


def test_the_hours_are_tested_with_what_the_site_measured(platform):
    # Two whole days before today: 5 h at 0.8 kW from 17:00 and 0.4 kW otherwise; the sun covers the day, so the grid supplies evening and night.
    def bought(first: float, last: float) -> float:
        rows = day_curve("2026-11-21")
        hours = [datetime.fromisoformat(stamp).hour + datetime.fromisoformat(stamp).minute / 60.0 for stamp in rows["local_times"]]
        return sum(watts for hour, watts in zip(hours, rows["series"]["grid_import"]) if first <= hour < last) / 12000.0

    peak, free = 2 * bought(15, 21), 2 * bought(11, 14)
    other = 2 * bought(0, 24) - peak - free
    lines = [{"name": "Supply charge", "quantity": 2, "rate": "1.5000", "amount": "3.00"},
             {"name": "Peak", "quantity": f"{peak:.3f}", "rate": "0.5000", "amount": f"{peak * 0.5:.2f}"},
             {"name": "Free", "quantity": f"{free:.3f}", "rate": "0.0000", "amount": "0.00"},
             {"name": "Other", "quantity": f"{other:.3f}", "rate": "0.3000", "amount": f"{other * 0.3:.2f}"}]
    total = sum(float(line["amount"]) for line in lines)
    bill = {"period": {"start": "2026-11-21", "end": "2026-11-22"}, "amounts_include_tax": False, "total_ex_tax": f"{total:.2f}", "lines": lines}
    reply = call(home_tools.check_bill(tariff=HOME_TARIFF, bill=bill, site_id="sungrow:1", test_hours=True))
    assert reply["reproduced"] is True and reply["hours_test"]["windows_fit"] is True, reply
    assert [day for kind, day in platform.asked if kind == "curve"] == ["2026-11-21", "2026-11-22", "2026-11-23"]
    old = {**bill, "period": {"start": "2026-09-01", "end": "2026-09-02"}}
    skipped = call(home_tools.check_bill(tariff=HOME_TARIFF, bill=old, site_id="sungrow:1", test_hours=True))
    assert "hours_test" not in skipped and any("35 days" in note for note in skipped["notes"])
    assert "site_id" in call(home_tools.check_bill(tariff=HOME_TARIFF, bill=bill, test_hours=True))["error"]


def test_a_tariff_on_another_clock_zone_than_the_site_is_pointed_out(platform):
    elsewhere = {**HOME_TARIFF, "timezone": "Australia/Sydney", "holidays": "AU-NSW", "jurisdiction": "NSW"}
    reply = call(home_tools.check_bill(tariff=elsewhere, bill=BILL, site_id="sungrow:1"))
    assert any("Australia/Sydney" in note and ZONE in note for note in reply["notes"])


# ── set_home_profile ──

def test_the_profile_says_what_a_plan_still_needs(platform):
    empty = call(home_tools.set_home_profile(site_id="sungrow:1"))
    assert empty["has_tariff"] is False and empty["ready_for_a_plan"] is False
    assert any("bill" in item for item in empty["missing"]) and any("latitude" in item for item in empty["missing"])
    assert platform.asked == [], "reading a profile asks the platform nothing"
    placed = call(home_tools.set_home_profile(site_id="sungrow:1", latitude=-34.9285, longitude=138.6007, reserve_percent=30,
                                              adjustments=[{"from": "2026-12-20", "to": "2027-01-05", "scale": 0.3, "note": "away"}]))
    assert placed["latitude"] == -34.9 and placed["longitude"] == 138.6, "kept to 0.1 degree: enough for a forecast, no more"
    assert placed["reserve_percent"] == 30 and placed["adjustments"][0]["note"] == "away"
    assert [item for item in placed["missing"] if "latitude" in item] == []


def test_a_tariff_saved_without_a_bill_is_kept_as_unconfirmed(platform):
    call(home_tools.check_bill(tariff=HOME_TARIFF, bill=BILL, site_id="sungrow:1"))
    assert profile.load("sungrow:1").tariff_confirmed_by_bill is True
    changed = call(home_tools.set_home_profile(site_id="sungrow:1", tariff={**HOME_TARIFF, "name": "Typed in"}))
    assert changed["tariff_name"] == "Typed in" and changed["tariff_confirmed_by_bill"] is False
    assert any("not confirmed" in item for item in changed["cautions"])


def test_fields_can_be_cleared_and_unknown_ones_are_refused(platform):
    ready_home()
    cleared = call(home_tools.set_home_profile(site_id="sungrow:1", clear=["tariff", "latitude"]))
    assert cleared["has_tariff"] is False and cleared["latitude"] is None and cleared["longitude"] == 138.6
    assert "error" in call(home_tools.set_home_profile(site_id="sungrow:1", clear=["updated"]))
    assert "error" in call(home_tools.set_home_profile(site_id="sungrow:1", latitude=123.0))


def test_a_profile_is_not_started_for_a_site_the_key_cannot_see(platform):
    reply = call(home_tools.set_home_profile(site_id="sungrow:999", latitude=-34.9, longitude=138.6))
    assert "404" in reply["error"] and profile.load("sungrow:999") is None


# ── find_retail_plan ──

def test_the_published_plan_is_looked_up_with_the_package_s_own_fetch(platform, monkeypatch):
    from test_home_energy_plans import Service

    service = Service()
    monkeypatch.setattr(plans, "fetch_json", service)
    found = call(home_tools.find_retail_plan(retailer="1st energy", plan="solar max", postcode="5000"))
    assert found["matches"] == 1 and found["plans"][0]["plan_id"] == "SOL1@EME"
    one = call(home_tools.find_retail_plan(retailer="1st energy", plan_id="SAV1@EME", network="sapn"))
    assert one["plan_id"] == "SAV1@EME" and one["tariff"]["customer_class"] == "residential"
    assert "several retailers" in call(home_tools.find_retail_plan(retailer="energy", postcode="5000"))["error"]


# ── plan_home_energy ──

def test_a_plan_needs_the_bill_first(platform):
    reply = call(home_tools.plan_home_energy(site_id="sungrow:1"))
    assert "bill" in reply["error"] and "check_bill" in reply["error"]


def test_the_plan_reads_the_site_once_and_keeps_past_days(platform):
    ready_home()
    reply = call(home_tools.plan_home_energy(site_id="sungrow:1", hours=48))
    assert reply["period"]["from"] == "2026-11-23 20:30" and reply["recommendation"]["change_settings"] is True
    assert reply["apply"]["tool"] == "set_energy_mode" and reply["tariff"]["confirmed_by_bill"] is True
    assert any("yes" in step for step in reply["next_steps"])
    first = [day for kind, day in platform.asked if kind == "curve"]
    assert len(first) == 28 and first[-1] == "2026-11-23"
    platform.asked.clear()
    call(home_tools.plan_home_energy(site_id="sungrow:1", hours=24))
    assert [day for kind, day in platform.asked if kind == "curve"] == ["2026-11-23"], "finished days are kept on this computer"
    kept = Path(profile.site_dir("sungrow:1")) / "history"
    assert len(list(kept.glob("*.json"))) == 27


def test_a_site_with_no_live_reading_is_planned_from_its_last_known_charge(platform):
    ready_home()
    platform.live = False
    reply = call(home_tools.plan_home_energy(site_id="sungrow:1"))
    assert reply["battery_now_pct"] == 78.0 and any("last reading" in line for line in reply["warnings"])


def test_a_review_speaks_once_and_then_keeps_quiet(platform):
    ready_home()
    platform.running = {"status": "active", "name": "Evening plan", "expires_at": "2026-11-23T11:40:00+00:00", "restore_to": "forced",
                        "rules": [{"when": [{"metric": "hour", "operator": "between", "low": 18.0, "high": 21.0}],
                                   "then": {"action": "discharge", "power_w": 4267, "stop_soc": 30}}]}
    first = call(home_tools.plan_home_energy(site_id="sungrow:1", mode="review"))
    assert first["review"]["advice"] == "change" and first["review"]["tell_owner"] is True
    assert "22:10" in first["review"]["message"], "the strategy ends at 22:10 local time, two hours from now"
    assert first["plan"]["present_settings_end"]["returns_to"] == "forced"
    again = call(home_tools.plan_home_energy(site_id="sungrow:1", mode="review"))
    assert again["review"]["advice"] == "change" and again["review"]["tell_owner"] is False


def test_trouble_comes_back_as_data_the_assistant_can_read(platform):
    ready_home()
    profile.save(profile.changed(None, site_id="sungrow:2", tariff=HOME_TARIFF, latitude=-34.9, longitude=138.6))
    assert "404" in call(home_tools.plan_home_energy(site_id="sungrow:2"))["error"], "a profile left behind for a site this key no longer sees"
    assert "1 to 72" in call(home_tools.plan_home_energy(site_id="sungrow:1", hours=200))["error"]
    assert "site id" in call(home_tools.plan_home_energy(site_id="../etc"))["error"]


def test_the_tools_register_with_titles_and_say_what_they_change():
    names = [tool.__name__ for tool in home_tools.TOOLS]
    assert names == ["get_home_energy_guide", "find_retail_plan", "check_bill", "set_home_profile", "plan_home_energy"]
    assert set(names) == set(home_tools.HINTS)
    assert home_tools.HINTS["plan_home_energy"][1] is True, "a plan changes nothing on the site"
    assert home_tools.HINTS["check_bill"][1] is False and home_tools.HINTS["set_home_profile"][1] is False, "both save to the profile"


# ── found in review ──

def test_a_bill_with_the_supply_charge_alone_confirms_nothing(platform):
    wild = {**HOME_TARIFF, "charges": [{**charge, "rate": 5.0} if charge["name"] == "Peak" else charge for charge in HOME_TARIFF["charges"]]}
    supply_only = {"period": BILL["period"], "amounts_include_tax": False, "total_ex_tax": "45.00", "lines": [BILL["lines"][0]]}
    reply = call(home_tools.check_bill(tariff=wild, bill=supply_only, site_id="sungrow:1"))
    assert reply["reproduced"] is True and reply["proven_by_the_bill"] is False
    assert reply["saved"]["saved"] is False and "proves no usage rate" in reply["saved"]["why"]
    assert profile.load("sungrow:1") is None


def test_what_the_confirming_bill_did_not_show_follows_the_tariff_into_every_plan(platform):
    from test_home_energy_bills import SHORT_BILL

    reply = call(home_tools.check_bill(tariff=HOME_TARIFF, bill=SHORT_BILL, site_id="sungrow:1"))
    assert reply["saved"]["saved"] is True and reply["saved"]["charges_not_on_the_bill"] == ["Feed-in evening", "Feed-in other"]
    assert profile.load("sungrow:1").tariff_untested == ("Feed-in evening", "Feed-in other")
    call(home_tools.set_home_profile(site_id="sungrow:1", latitude=-34.9, longitude=138.6))
    plan = call(home_tools.plan_home_energy(site_id="sungrow:1", hours=24))
    assert plan["tariff"]["confirmed_by_bill"] is True and plan["tariff"]["not_on_the_bill"] == ["Feed-in evening", "Feed-in other"]
    assert any("had no line for: Feed-in evening, Feed-in other" in line for line in plan["warnings"])


def test_a_proven_tariff_with_a_part_not_captured_is_kept_and_only_the_plan_waits(platform):
    partial = {**HOME_TARIFF, "unmodelled": ["the rate above 50 kWh a day in the free hours is not printed"]}
    reply = call(home_tools.check_bill(tariff=partial, bill=BILL, site_id="sungrow:1"))
    assert reply["reproduced"] is True and reply["saved"]["saved"] is True and reply["ready_for_planning"] is False
    kept = call(home_tools.set_home_profile(site_id="sungrow:1", latitude=-34.9, longitude=138.6))
    assert kept["tariff_confirmed_by_bill"] is True and any("50 kWh" in item for item in kept["missing"])
    assert "50 kWh" in call(home_tools.plan_home_energy(site_id="sungrow:1"))["error"]


def test_hours_that_the_site_s_own_meter_contradicts_are_not_saved_as_confirmed(platform):
    from test_home_energy_bills import SHORT_BILL

    bill = {**SHORT_BILL, "period": {"start": "2026-11-20", "end": "2026-11-22"}}      # prints 36 kWh at peak; this site bought almost none then
    reply = call(home_tools.check_bill(tariff=HOME_TARIFF, bill=bill, site_id="sungrow:1", test_hours=True))
    assert reply["reproduced"] is True and reply["hours_test"]["windows_fit"] is False and reply["hours_test"]["data_covers_the_period"] is True
    assert reply["saved"]["saved"] is False and "time windows" in reply["saved"]["why"]
    assert profile.load("sungrow:1") is None


def test_a_home_s_history_is_closed_to_other_users_even_before_a_profile_exists(platform, tmp_path):
    from test_home_energy_bills import SHORT_BILL

    wrong = {**HOME_TARIFF, "charges": [{**charge, "rate": 0.55} if charge["name"] == "Peak" else charge for charge in HOME_TARIFF["charges"]]}
    bill = {**SHORT_BILL, "period": {"start": "2026-11-20", "end": "2026-11-22"}}
    assert call(home_tools.check_bill(tariff=wrong, bill=bill, site_id="sungrow:1", test_hours=True))["saved"]["saved"] is False
    site = profile.site_dir("sungrow:1")
    for folder in (tmp_path / "homes", site, site / "history"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, folder
    kept = sorted((site / "history").glob("*.json"))
    assert len(kept) == 3 and all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in kept)


def test_days_the_platform_has_nothing_for_are_counted_in_the_plan(platform):
    ready_home()
    platform.refused_days = {"2026-11-03": "404: no data for that day", "2026-11-04": "502: the vendor cloud did not answer"}
    reply = call(home_tools.plan_home_energy(site_id="sungrow:1", hours=24))
    assert any(line.startswith("2 of the last 28 days gave no history (first: 2026-11-03)") for line in reply["warnings"])
    platform.refused_days = {"2026-11-03": "429: rate limit exceeded"}
    throttled = call(home_tools.plan_home_energy(site_id="sungrow:1", hours=24))
    assert "429" in throttled["error"], "a throttled read is an error, not a plan on a thinner history"


def test_a_plan_of_a_length_that_cannot_be_is_refused_before_the_platform_is_asked(platform):
    ready_home()
    assert "1 to 72" in call(home_tools.plan_home_energy(site_id="sungrow:1", hours=0))["error"]
    assert platform.asked == []


def test_a_site_whose_time_zone_the_platform_does_not_know_is_said_in_words(platform, monkeypatch):
    ready_home()
    monkeypatch.setattr(home_tools, "_now", CLOCK)
    platform.site_facts = {**SITE, "timezone": None}
    assert "time zone" in call(home_tools.plan_home_energy(site_id="sungrow:1"))["error"]
    platform.site_facts = {**SITE, "timezone": "Mars/Olympus"}
    assert "not known on this computer" in call(home_tools.plan_home_energy(site_id="sungrow:1"))["error"]


def test_whatever_goes_wrong_comes_back_as_words_without_a_path_of_this_computer(platform, tmp_path, monkeypatch):
    ready_home()
    platform.site_facts = ["not", "an", "object"]                # a reply of the wrong shape from the platform
    odd = call(home_tools.plan_home_energy(site_id="sungrow:1"))
    assert "something unexpected went wrong" in odd["error"] and "nothing was changed on the site" in odd["error"]
    deep = call(home_tools.check_bill(tariff=HOME_TARIFF, bill="[" * 50_000 + "]" * 50_000))
    assert "error" in deep and "Traceback" not in deep["error"]
    blocked = tmp_path / "a-file-where-the-folder-should-be"
    blocked.write_text("x", encoding="utf-8")
    monkeypatch.setenv("AIVY_HOME", str(blocked))
    unreadable = call(home_tools.set_home_profile(site_id="sungrow:1", latitude=-34.9, longitude=138.6))
    assert "cannot be read" in unreadable["error"] and str(tmp_path) not in unreadable["error"]
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)                                     # may be read, not written
    monkeypatch.setenv("AIVY_HOME", str(locked))
    refused = call(home_tools.set_home_profile(site_id="sungrow:1", latitude=-34.9, longitude=138.6))
    assert "could not be read or written (PermissionError)" in refused["error"] and str(tmp_path) not in refused["error"]


def test_identifying_details_cannot_ride_along_in_a_tariff_or_in_notes(platform):
    tagged = {**HOME_TARIFF, "customer_name": "A Person", "nmi": "20012345678"}
    assert "not part of a household tariff" in call(home_tools.check_bill(tariff=tagged, bill=BILL, site_id="sungrow:1"))["error"]
    assert "not part of a household tariff" in call(home_tools.set_home_profile(site_id="sungrow:1", tariff=tagged))["error"]
    assert "numbers" in call(home_tools.set_home_profile(site_id="sungrow:1", notes="account 123456789012"))["error"]
    assert profile.load("sungrow:1") is None
