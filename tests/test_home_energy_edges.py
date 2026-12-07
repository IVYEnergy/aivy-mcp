"""Home energy: the edges. Services that do not answer, days without history, rates that step up within a day."""
from __future__ import annotations

import asyncio
from datetime import datetime

import httpx
import pytest

from aivy_mcp.client import AivyError
from aivy_mcp.home_energy import fetching, history, outlook, planning, plans, profile, tariffs, weather
from aivy_mcp.tariffkit.plan_inputs import ForecastError
from home_energy_samples import HOME_TARIFF, ZONE, curve
from test_home_energy_planning import FLAT_TARIFF, NOW, SITE, home, readings
from test_home_energy_planning import weather as sunlight

# Free power for the first 50 kWh of each day in the middle of the day, and a feed-in rate that steps down after 30 kWh.
STEPPED = {**HOME_TARIFF, "id": "home.test.stepped", "charges": [
    {"kind": "fixed", "name": "Supply charge", "rate": 1.2, "per": "day"},
    {"kind": "energy", "name": "Peak", "period": "peak", "rate": 0.5, "when": [{"days": "all", "times": [["15:00", "21:00"]]}]},
    {"kind": "energy", "name": "Free power", "period": "free", "blocks": [{"upto": 50, "rate": 0}, {"rate": 0.3}], "block_period": "day",
     "when": [{"days": "all", "times": [["11:00", "14:00"]]}]},
    {"kind": "energy", "name": "Off-peak", "period": "offpeak", "rate": 0.3, "otherwise": True},
    {"kind": "energy", "name": "Feed-in evening", "register": "export", "period": "evening", "blocks": [{"upto": 30, "rate": 0.15}, {"rate": 0.05}],
     "block_period": "day", "credit": True, "taxable": False, "when": [{"days": "all", "times": [["18:00", "21:00"]]}]},
    {"kind": "energy", "name": "Feed-in other", "register": "export", "period": "other", "rate": 0.05, "credit": True, "taxable": False,
     "otherwise": True}]}


def answers(monkeypatch, replies: list) -> list:
    """Make the one way out return the given (status, body) pairs in turn (an exception in the list is raised); returns the addresses asked."""
    calls: list = []

    def read(url: str, headers: dict) -> tuple:
        calls.append(url)
        reply = replies[min(len(calls), len(replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(fetching, "read", read)
    return calls


# ── services that do not answer ──

def test_a_service_is_asked_again_and_a_refusal_is_final(monkeypatch):
    calls = answers(monkeypatch, [httpx.ConnectError("no route"), (503, b"busy"), (200, b'{"ok": true}')])
    assert fetching.get_json("https://example.test/x", {}, "the service") == {"ok": True} and len(calls) == 3
    calls = answers(monkeypatch, [(404, b"no such thing")])
    with pytest.raises(fetching.Unanswered) as refusal:
        fetching.get_json("https://example.test/x", {}, "the service")
    assert len(calls) == 1 and refusal.value.final and "refused the request (404)" in str(refusal.value)
    for useless in ((200, b'["not", "an", "object"]'), (200, b"<html>"), (302, b"moved"), httpx.ReadTimeout("slow"),
                    fetching.Unanswered("the answer took too long to arrive")):
        calls = answers(monkeypatch, [useless])
        with pytest.raises(fetching.Unanswered) as failure:
            fetching.get_json("https://example.test/x", {}, "the service")
        assert len(calls) == fetching.ATTEMPTS and "try again later" in str(failure.value)
    calls = answers(monkeypatch, [fetching.Unanswered("the answer is larger than any real one: it was dropped", final=True)])
    with pytest.raises(fetching.Unanswered):
        fetching.get_json("https://example.test/x", {}, "the service")
    assert len(calls) == 1, "an answer that is too large is not asked for again"


def test_an_answer_is_dropped_once_it_is_larger_than_any_real_one(monkeypatch):
    class Stream:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *problem) -> bool:
            return False

        @staticmethod
        def iter_bytes():
            while True:
                yield b"x" * 1_000_000

    seen = {}

    def stream(method: str, url: str, **options):
        seen.update(method=method, **options)
        return Stream()

    monkeypatch.setattr(fetching.httpx, "stream", stream)
    with pytest.raises(fetching.Unanswered) as dropped:
        fetching.read("https://example.test/endless", {})
    assert dropped.value.final and seen["follow_redirects"] is False and seen["method"] == "GET"


def test_each_service_reports_trouble_in_its_own_words(monkeypatch):
    answers(monkeypatch, [(400, b"bad latitude")])
    with pytest.raises(ForecastError) as weatherless:
        weather.fetch_json("https://example.test/forecast")
    assert "the weather service refused the request (400)" in str(weatherless.value) and "no plan is made" in str(weatherless.value)
    with pytest.raises(plans.LookupFailed) as planless:
        plans.fetch_json("https://example.test/plans/X", "3")
    assert "the plan service refused the request (400)" in str(planless.value)


def test_a_plan_with_no_sunlight_forecast_says_so_instead_of_guessing():
    def down(url: str) -> dict:
        raise ForecastError("the weather service could not be reached")

    with pytest.raises(planning.PlanError) as failure:
        planning.make(home(), SITE, {"soc_pct": 78.0}, readings(), None, NOW, 48, down)
    assert "weather service" in str(failure.value)


# ── days without history ──

class Patchy:
    """A site connected on the 22nd: earlier days have nothing."""

    def __init__(self, today_fails: bool = False) -> None:
        self.today_fails = today_fails

    async def curve(self, site_id: str, range_: str = "1d", day: str | None = None) -> dict:
        if day < "2026-11-22" or (self.today_fails and day == "2026-11-23"):
            raise AivyError("404: no data for that day")
        return curve(day)


def test_days_before_the_site_was_connected_are_left_out(tmp_path):
    loaded = asyncio.run(history.load(Patchy(), "sungrow:1", days=5, now=datetime(2026, 11, 23, 9, 0), cache=tmp_path))
    assert {row.start.date().isoformat() for row in loaded.readings} == {"2026-11-22", "2026-11-23"}
    assert loaded.missing == ("2026-11-19", "2026-11-20", "2026-11-21")
    assert loaded.note().startswith("3 of the last 5 days gave no history (first: 2026-11-19)")
    assert sorted(path.name for path in tmp_path.glob("*.json")) == ["2026-11-22.json"], "only a finished day that answered is kept"


def test_a_site_that_cannot_be_read_today_is_an_error_not_an_empty_history(tmp_path):
    with pytest.raises(AivyError):
        asyncio.run(history.load(Patchy(today_fails=True), "sungrow:1", days=3, now=datetime(2026, 11, 23, 9, 0), cache=tmp_path))
    with pytest.raises(ValueError):
        asyncio.run(history.load(Patchy(), "sungrow:1", days=99, now=datetime(2026, 11, 23, 9, 0)))


def test_a_damaged_copy_of_a_day_is_read_again(tmp_path):
    (tmp_path / "2026-11-22.json").write_text("{half a file", encoding="utf-8")
    loaded = asyncio.run(history.load(Patchy(), "sungrow:1", days=2, now=datetime(2026, 11, 23, 9, 0), cache=tmp_path))
    assert len(loaded.readings) == 2 * 288
    (tmp_path / "2026-11-22.json").write_text('["valid JSON", "of the wrong shape"]', encoding="utf-8")
    assert len(asyncio.run(history.load(Patchy(), "sungrow:1", days=2, now=datetime(2026, 11, 23, 9, 0), cache=tmp_path)).readings) == 2 * 288


def test_too_little_history_is_said_in_plain_words():
    with pytest.raises(ValueError) as nothing:
        history.consumption([], ZONE)
    assert "no complete half hour" in str(nothing.value)
    assert history.lowest_soc([]) is None and history.standby_kw([]) == 0.0
    assert outlook.usual_solar([], ZONE) is None


# ── rates that step up within a day ──

def test_stepped_rates_are_planned_and_the_owner_is_told_where_the_step_is():
    out = planning.make(home(STEPPED), SITE, {"soc_pct": 78.0}, readings(), None, NOW, 48, sunlight)
    prices = {row["per_kwh"]: row for row in out["use"]["grid_price_by_time"]}
    assert prices[0.0]["from"] == "2026-11-24 11:00", "the first step of the free hours is what is shown"
    assert out["use"]["price_notes"] == ["'Free power': 0.0000 per kWh for the first 50 kWh of the day, then 0.3300; the first step is the price shown"]
    assert out["ways"]["best_schedule"]["cost"] <= out["ways"]["recommended_settings"]["cost"] + 0.05
    sold = [slot for slot in (out["apply"] or {"arguments": {"time_slots": []}})["arguments"].get("time_slots", []) if slot["type"] == "discharge"]
    assert all("17:00" <= slot["start"] <= "21:00" for slot in sold), "selling belongs in the evening feed-in window"


def test_charge_left_over_is_counted_at_the_cheapest_way_to_put_it_back():
    out = planning.make(home(FLAT_TARIFF), SITE, {"soc_pct": 78.0}, readings(), None, NOW, 48, sunlight)
    assert "put back for (0.0527 per kWh)" in out["gain_reading"], "the 0.05 feed-in given up by storing spare solar, over a one-way efficiency of about 0.95"
    assert "could have saved (0.3131 per kWh)" in out["gain_reading"], "the 0.33 a kWh from the grid costs, less the loss on the way out"
    free = planning.make(home(), SITE, {"soc_pct": 78.0}, readings(), None, NOW, 48, sunlight)
    assert "put back for (0.0000 per kWh)" in free["gain_reading"], "with free hours in the day, putting energy back costs nothing"


def test_a_tariff_is_described_charge_by_charge():
    lines = tariffs.describe(tariffs.household_tariff({**STEPPED, "charges": [*STEPPED["charges"], {
        "kind": "discount", "name": "Pay on time", "percent": 5, "applies_to": "bill", "condition": "paid by the due date"}]}))
    assert lines[0] == "prices are before GST; hours are on the 'local' clock in Australia/Adelaide"
    assert "Supply charge: 1.2 per day" in lines
    assert any(line.startswith("Free power: per kWh by day: up to 50 kWh 0, above that 0.3") and "11:00-14:00" in line for line in lines)
    assert any(line.startswith("Feed-in other: 0.05 per kWh (paid to the customer on export; at all other times)") for line in lines)
    assert "Pay on time: 5 per cent off the bill, only if: paid by the due date" in lines


def test_a_profile_cleared_of_nothing_or_of_no_profile_is_left_as_it_is():
    assert profile.cleared(None, ("tariff",)) is None
    saved = profile.changed(None, site_id="sungrow:1", latitude=-34.9, longitude=138.6)
    assert profile.cleared(saved, ()) is saved
    with pytest.raises(ValueError):
        profile.cleared(saved, ("tariff_confirmed_by_bill",))


class Throttled:
    """The platform itself refuses: a rate limit, a key that no longer works, no connection."""

    def __init__(self, message: str) -> None:
        self.message = message

    async def curve(self, site_id: str, range_: str = "1d", day: str | None = None) -> dict:
        if day == "2026-11-21":
            raise AivyError(self.message)
        return curve(day)


@pytest.mark.parametrize("message", ["429: rate limit exceeded", "401: the key was revoked", "could not reach the Aivy API at https://example.test"])
def test_the_platform_refusing_is_an_error_never_a_thinner_history(tmp_path, message):
    with pytest.raises(AivyError):
        asyncio.run(history.load(Throttled(message), "sungrow:1", days=4, now=datetime(2026, 11, 23, 9, 0), cache=tmp_path))


def test_a_day_the_vendor_did_not_answer_for_is_counted_missing(tmp_path):
    loaded = asyncio.run(history.load(Throttled("502: the vendor cloud did not answer"), "sungrow:1", days=4, now=datetime(2026, 11, 23, 9, 0)))
    assert loaded.missing == ("2026-11-21",) and len(loaded.readings) == 3 * 288
