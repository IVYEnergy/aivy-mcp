"""Home energy: the scheduled review says when the owner should hear from their assistant, and stays quiet otherwise."""
from __future__ import annotations

import stat
from datetime import datetime

from aivy_mcp.home_energy import review

NOW = datetime(2026, 11, 24, 16, 0)
ZONE = "Australia/Adelaide"


def plan(change: bool | None = False, gain: float = 0.0, low_days: tuple = (), ends: dict | None = None) -> dict:
    words = ["2026-11-25 11:40 to 14:00: charge at up to 10 kW until 100%"] if change else []
    slots = [{"type": "charge", "start": "11:30", "end": "13:50", "power": 10000, "target_soc": 100}] if change else []
    return {"site_id": "sungrow:1", "currency": "AUD", "period": {"from": "2026-11-24 16:00", "hours": 48, "timezone": ZONE},
            "forecast": {"solar_usual_kwh_per_day": 40.0, "solar_low_days": [{"day": day, "kwh": 12.0} for day in low_days]},
            "recommendation": {"change_settings": change, "gain_of_setting_it_now": gain, "gain_if_set_every_day": gain, "in_words": words, "later_days": []},
            "apply": {"tool": "set_energy_mode", "arguments": {"site_id": "sungrow:1", "mode": "forced", "time_slots": slots}} if change else None,
            "present_settings_end": ends, "review_by": "2026-11-25 14:00"}


def test_with_nothing_new_the_review_is_quiet():
    result = review.assess(plan(), None, NOW)
    assert result["advice"] == "none" and result["tell_owner"] is False and result["reasons"] == []
    assert result["next_review_by"] == "2026-11-25 14:00"


def test_settings_that_are_clearly_better_are_worth_a_message():
    result = review.assess(plan(change=True, gain=1.2), None, NOW)
    assert result["advice"] == "change" and result["tell_owner"] is True
    assert "AUD 1.20" in result["message"] and "charge at up to 10 kW" in result["message"]
    assert "if the forecasts hold" in result["message"] and "yes" in result["message"].lower()


def test_a_gain_of_a_few_cents_is_not_worth_interrupting_anyone():
    result = review.assess(plan(change=True, gain=0.2), None, NOW)
    assert result["advice"] == "none" and result["tell_owner"] is False


def test_settings_about_to_run_out_are_flagged_before_they_do():
    ends = {"what": "the strategy 'Evening plan'", "at": "2026-11-24 18:30", "returns_to": "forced", "what_follows_is_priced": False}
    result = review.assess(plan(ends=ends), None, NOW)
    assert result["advice"] == "change" and result["tell_owner"] is True
    assert "18:30" in result["message"] and "forced" in result["message"]
    later = review.assess(plan(ends={**ends, "at": "2026-11-25 09:00"}), None, NOW)
    assert later["advice"] == "none", "seventeen hours is not about to run out"
    priced = review.assess(plan(ends={**ends, "what_follows_is_priced": True}), None, NOW)
    assert priced["advice"] == "none", "what the site returns to is in the plan's own gain, which says there is nothing to win"


def test_a_dull_day_ahead_is_mentioned_without_asking_for_a_change():
    result = review.assess(plan(low_days=("2026-11-25",)), None, NOW)
    assert result["advice"] == "attention" and result["tell_owner"] is True
    assert "2026-11-25" in result["message"] and "12" in result["message"] and "40" in result["message"]


def test_the_same_news_is_not_repeated_within_half_a_day():
    first = review.assess(plan(change=True, gain=1.2), None, NOW)
    again = review.assess(plan(change=True, gain=1.3), first["state"], datetime(2026, 11, 24, 19, 0))
    assert again["advice"] == "change" and again["tell_owner"] is False and "already" in again["note"]
    next_day = review.assess(plan(change=True, gain=1.3), first["state"], datetime(2026, 11, 25, 5, 0))
    assert next_day["tell_owner"] is True
    different = review.assess(plan(low_days=("2026-11-26",)), first["state"], datetime(2026, 11, 24, 19, 0))
    assert different["tell_owner"] is True, "different news is told at once"


def test_what_was_last_told_is_kept_for_the_owner_only(tmp_path, monkeypatch):
    monkeypatch.setenv("AIVY_HOME", str(tmp_path))
    assert review.load_state("sungrow:1") is None
    told = review.assess(plan(change=True, gain=1.2), None, NOW)["state"]
    review.save_state("sungrow:1", told)
    assert review.load_state("sungrow:1") == told
    kept = tmp_path / "homes" / "sungrow@1" / "review.json"
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    kept.write_text("not json", encoding="utf-8")
    assert review.load_state("sungrow:1") is None, "a damaged note is treated as nothing told"


def test_when_the_present_settings_end_is_read_from_the_strategy_or_the_mode():
    strategy = {"status": "active", "name": "Evening plan", "expires_at": "2026-11-24T08:58:00+00:00", "restore_to": "forced"}
    assert review.settings_end(strategy, {}, ZONE) == {"what": "the strategy 'Evening plan'", "at": "2026-11-24 19:28", "returns_to": "forced"}
    mode = {"energy_mode": "forced", "reverts_at": "2026-11-24T08:58:00+00:00", "reverts_to": "selfConsumption"}
    assert review.settings_end({"status": "ended"}, mode, ZONE) == {"what": "the time-boxed 'forced' mode", "at": "2026-11-24 19:28",
                                                                    "returns_to": "selfConsumption"}
    assert review.settings_end({"status": "none"}, {"energy_mode": "selfConsumption"}, ZONE) is None
    assert review.settings_end({"status": "active", "expires_at": "not a time"}, {}, ZONE) is None


def test_a_message_never_asks_for_a_yes_when_there_is_nothing_to_set():
    ends = {"what": "the time-boxed 'forced' mode", "at": "2026-11-24 18:30", "returns_to": "forced", "what_follows_is_priced": False}
    nothing = review.assess(plan(ends=ends), None, NOW)
    assert nothing["advice"] == "change" and "nothing to approve" in nothing["message"] and "Say yes" not in nothing["message"]
    carry = {**plan(ends=ends), "apply": {"tool": "set_energy_mode", "arguments": {"time_slots": [{"type": "discharge", "start": "17:50", "stop_soc": 30}]}}}
    carry["recommendation"] = {**carry["recommendation"], "in_words": ["2026-11-24 18:00 to 21:00: discharge at 10 kW down to 30%"]}
    offered = review.assess(carry, None, NOW)
    assert "Settings that carry the plan on: 2026-11-24 18:00" in offered["message"] and "Say yes" in offered["message"]
    assert "Recommended battery settings" not in offered["message"], "they are not better than the present ones: they replace settings that end"


def test_the_same_settings_set_from_a_later_moment_are_the_same_news():
    def with_start(start: str) -> dict:
        base = plan(change=True, gain=1.2)
        base["apply"]["arguments"]["time_slots"] = [{"type": "discharge", "start": start, "end": "20:50", "power": 10000, "stop_soc": 30}]
        return base

    first = review.assess(with_start("16:00"), None, NOW)
    later = review.assess(with_start("16:30"), first["state"], datetime(2026, 11, 24, 16, 30))
    assert later["tell_owner"] is False, "a window already under way starts at 'now', which moves with every run"
