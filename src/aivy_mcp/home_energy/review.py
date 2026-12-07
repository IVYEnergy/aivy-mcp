"""The scheduled review: should the owner hear from their assistant now, and with what?

An MCP server cannot start a conversation. What it can do is make a check cheap and its answer unambiguous, so
that the owner's assistant runs it on a schedule (most hosts have one) and speaks up only when there is
something to decide. The review reads a fresh plan and answers with one of three words:

  none       nothing to tell: stay quiet
  change     new battery settings are clearly better, or the ones set through Aivy are about to run out
  attention  nothing to set, but the days ahead differ from habit (little sun): the owner may want to shift use

What was last told is kept beside the profile, so the same news is not repeated run after run.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aivy_mcp.home_energy import files, profile

NONE, CHANGE, ATTENTION = "none", "change", "attention"
CHANGE_GAIN = 0.50                                     # a change must be worth this much over the period to send a message
LAPSE_HOURS = 3.0                                      # settings ending within this long are "about to run out"
REPEAT_HOURS = 12.0                                    # the same news is not told again sooner than this
STAMP = "%Y-%m-%d %H:%M"
STATE_FILE = "review.json"


def settings_end(strategy: Mapping[str, Any], mode: Mapping[str, Any], zone: str) -> Optional[dict[str, Any]]:
    """When the settings now in force stop by themselves, in site local time, and what the site returns to."""
    if strategy.get("status") == "active" and strategy.get("expires_at"):
        what, stamp, back = f"the strategy '{strategy.get('name', '')}'", strategy["expires_at"], strategy.get("restore_to")
    elif mode.get("reverts_at"):
        what, stamp, back = f"the time-boxed '{mode.get('energy_mode', 'forced')}' mode", mode["reverts_at"], mode.get("reverts_to")
    else:
        return None
    try:
        moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        local = moment.astimezone(ZoneInfo(zone)) if moment.tzinfo else moment
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return {"what": what, "at": local.strftime(STAMP), "returns_to": back or "its previous mode"}


def _signature(advice: str, plan: Mapping[str, Any]) -> str:
    """What makes two pieces of news the same: the advice, the kind of settings proposed, the days it is about, the end it warns of.

    Slot times are left out on purpose: a window already under way is set from "now", which moves with every run.
    """
    slots = ((plan.get("apply") or {}).get("arguments") or {}).get("time_slots") or ()
    kinds = sorted((str(slot.get("type")), slot.get("target_soc", slot.get("stop_soc"))) for slot in slots if isinstance(slot, Mapping))
    days = [row.get("day") for row in (plan.get("forecast") or {}).get("solar_low_days") or ()]
    ends = (plan.get("present_settings_end") or {}).get("at")
    recommended = bool((plan.get("recommendation") or {}).get("change_settings"))
    text = json.dumps([advice, recommended, kinds, days, ends], sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _message(plan: Mapping[str, Any], advice: str, reasons: list[str]) -> str:
    recommendation = plan.get("recommendation") or {}
    words = recommendation.get("in_words") or ()
    parts = [f"Home energy check for {plan.get('site_id', 'your home')}: " + "; ".join(reasons) + "."]
    if advice != CHANGE:
        parts.append("Nothing needs setting; if you can move flexible use (washing, dishwasher, car charging), the plan lists the cheapest hours.")
    elif not plan.get("apply"):
        parts.append("No better settings are at hand, so there is nothing to approve; the site will simply run as it did before.")
    else:
        label = "Recommended battery settings" if recommendation.get("change_settings") else "Settings that carry the plan on"
        parts.append(f"{label}: " + ("; ".join(words) if words else "no time slots, the battery left to cover the home and store spare solar") + ".")
        parts.append("These figures hold if the forecasts hold. Say yes and they are set for the next 24 hours; nothing changes without your yes.")
    return " ".join(parts)


def assess(plan: Mapping[str, Any], previous: Optional[Mapping[str, Any]], now: datetime) -> dict[str, Any]:
    """What to tell the owner about a fresh plan, if anything. `now` is site local time; `previous` is the last state told."""
    recommendation, forecast = plan.get("recommendation") or {}, plan.get("forecast") or {}
    currency = plan.get("currency", "")
    gain = float(recommendation.get("gain_of_setting_it_now") or 0.0)
    advice, reasons = NONE, []
    if recommendation.get("change_settings") and gain >= CHANGE_GAIN:
        advice = CHANGE
        reasons.append(f"setting the battery differently for the next 24 hours would save about {currency} {gain:.2f} compared with leaving it as it is".replace("  ", " "))
    ends = plan.get("present_settings_end")
    if ends and not ends.get("what_follows_is_priced"):      # when what follows is priced, the gain above already speaks for it
        left = _hours_until(ends.get("at"), now)
        if left is not None and left <= LAPSE_HOURS:
            advice = CHANGE
            reasons.append(f"{ends.get('what', 'the present settings')} set through Aivy {'ends' if left > 0 else 'ended'} at {ends['at']}, "
                           f"after which the site {'returns' if left > 0 else 'returned'} to {ends.get('returns_to', 'its previous mode')}")
    low = forecast.get("solar_low_days") or ()
    if low:
        advice = advice if advice == CHANGE else ATTENTION
        usual = forecast.get("solar_usual_kwh_per_day")
        days = ", ".join(f"{row['day']} (about {row['kwh']:g} kWh)" for row in low)
        reasons.append(f"little sun is forecast on {days}, against the usual {usual:g} kWh a day, so the battery will fill less from solar")
    state = {"signature": _signature(advice, plan), "advice": advice, "told_at": now.strftime(STAMP)}
    result: dict[str, Any] = {"advice": advice, "tell_owner": advice != NONE, "reasons": reasons, "next_review_by": plan.get("review_by")}
    if advice == NONE:
        result["message"] = ""
        result["state"] = dict(previous) if previous else None
        return result
    result["message"] = _message(plan, advice, reasons)
    if previous is not None and _told_recently(previous, state, now):
        result.update(tell_owner=False, note=f"already told at {previous['told_at']}: not repeated within {REPEAT_HOURS:g} hours", state=dict(previous))
    else:
        result["state"] = state
    return result


def _hours_until(stamp: Any, now: datetime) -> Optional[float]:
    try:
        return (datetime.strptime(str(stamp), STAMP) - now).total_seconds() / 3600.0
    except ValueError:
        return None


def _told_recently(previous: Mapping[str, Any], state: Mapping[str, Any], now: datetime) -> bool:
    if previous.get("signature") != state["signature"]:
        return False
    try:
        return now - datetime.strptime(str(previous.get("told_at")), STAMP) < timedelta(hours=REPEAT_HOURS)
    except ValueError:
        return False


def load_state(site_id: str) -> Optional[dict[str, Any]]:
    """What the owner was last told, or None (also when the note cannot be read: better to tell twice than not at all)."""
    try:
        raw = json.loads((profile.site_dir(site_id) / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) and isinstance(raw.get("signature"), str) else None


def save_state(site_id: str, state: Mapping[str, Any]) -> None:
    files.write_private(profile.site_dir(site_id) / STATE_FILE, dict(state))


__all__ = ["ATTENTION", "CHANGE", "NONE", "assess", "load_state", "save_state", "settings_end"]
