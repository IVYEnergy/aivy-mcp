"""A home's plan for the next 24 to 72 hours: what to set on the battery, and what it is worth.

Three ways of running the battery are priced on the same forecast and the same tariff:
  present      the settings the site is on now, replayed as the device runs them
  recommended  time slots Aivy can carry out, taken from the best schedule and replayed the same way
  best         the cheapest schedule a solver finds, the yardstick; it may hold or pace the battery in ways
               a pair of time slots cannot, so it is shown and never promised
The recommendation is what would really run, so its figure is the one to quote.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from aivy_mcp.home_energy import history, outlook, site_model, slots, weather
from aivy_mcp.home_energy.profile import HomeProfile
from aivy_mcp.home_energy.site_model import Flows, SiteFacts, Window
from aivy_mcp.home_energy.slots import MAX_SLOTS, SETTINGS_HOURS
from aivy_mcp.home_energy.tariffs import household_tariff, reference_store, still_needed, summary
from aivy_mcp.tariffkit.calc import BillError, calculate
from aivy_mcp.tariffkit.model import Tariff
from aivy_mcp.tariffkit.plan_inputs import Array, ForecastError, solar_forecast, typical_use
from aivy_mcp.tariffkit.plan_model import Battery, Dispatch, Horizon, PlanError, Site, horizon
from aivy_mcp.tariffkit.planner import make_plan
from aivy_mcp.tariffkit.quantities import QuantityError
from aivy_mcp.tariffkit.usage import Interval, IntervalUsage, UsageError, instants

STEP_MINUTES = 30
STEP_HOURS = STEP_MINUTES / 60.0
MAX_HOURS = 72
PLATFORM_LAG_MINUTES = 10                              # measured on the first site: timed instructions start and end about this late
DEFAULT_RESERVE_PCT = 20.0
DEFAULT_ROUND_TRIP = 0.9
DEFAULT_MAX_KW = 5.0
DEFAULT_FLOOR_PCT = 10.0
WEAR_HURDLE = 0.05                                     # the battery is not cycled for less than this per kWh discharged
MIN_GAIN = 0.10                                        # a change must be worth this much while the setting lasts to be recommended
REVIEW_BEFORE_END = timedelta(hours=2)
NAME_LIMIT = 60
PERCENT = 100.0
STAMP = "%Y-%m-%d %H:%M"
SELF_CONSUMPTION = "selfConsumption"
WAYS_READING = ("costs are for the whole period in the tariff's currency, tax included; below zero means money earned. present_settings is "
                "the site left alone. recommended_settings is the time slots replayed as the device would run them, each later day's "
                "set in turn: the one to quote. best_schedule is the solver's yardstick; it may hold or pace the battery in ways time "
                "slots cannot")
NOT_OURS = "default mode"                              # the solver's own comparison with a battery left alone, which this plan replaces


@dataclass(frozen=True)
class Situation:
    """The site at the moment of planning."""

    zone: str
    now: datetime                                      # site local time
    soc_pct: float
    facts: SiteFacts
    present_slots: Optional[tuple]                     # None: the present mode cannot be replayed
    present_label: str
    strategy_running: bool
    notes: tuple
    cautions: tuple = ()                               # what about the reading itself the owner should hear
    ends_at: Optional[datetime] = None                 # when time-boxed settings stop by themselves
    after_slots: Optional[tuple] = None                # the slots the site then returns to; None: not known here
    returns_to: str = ""

    @property
    def left_alone_is_known(self) -> bool:
        """Whether "do nothing" can be followed through the whole period, the end of time-boxed settings included."""
        return self.present_slots is not None and (self.ends_at is None or self.after_slots is not None)


@dataclass(frozen=True)
class Schedules:
    """The three ways, as flows over the forecast period."""

    present: Flows                                     # the site left alone
    once: Flows                                        # the recommended settings for 24 hours, the site then back on its own
    recommended: Flows                                 # the recommended settings, each later day's set in turn
    best: Dispatch
    windows: tuple                                     # the recommended windows, the first day's limited to what one setting can hold
    left_out: int                                      # windows of the first day that did not fit
    reserve_pct: float
    warnings: tuple


def _capacity(profile: HomeProfile, measured: Optional[history.BatteryFacts], site: Mapping[str, Any]) -> tuple[float, str]:
    if profile.battery_kwh:
        return profile.battery_kwh, f"battery: {profile.battery_kwh:g} kWh usable, as saved in the profile"
    if measured:
        typed = site.get("battery_capacity_kwh")
        beside = f" (the platform has {typed:g} kWh entered)" if typed else ""
        return measured.kwh_per_100_pct, f"battery: {measured.kwh_per_100_pct:g} kWh for 100% of its charge scale, measured from the history{beside}"
    if site.get("battery_capacity_kwh"):
        return float(site["battery_capacity_kwh"]), f"battery: {site['battery_capacity_kwh']:g} kWh as entered on the platform (not measured: too little history)"
    raise PlanError("the battery's size is not known: save battery_kwh with set_home_profile")


def _named(text: Any) -> str:
    """A name that came from outside (a strategy's), as one short printable line."""
    plain = " ".join("".join(character if character.isprintable() else " " for character in str(text or "")).split())
    return plain if len(plain) <= NAME_LIMIT else plain[: NAME_LIMIT - 1] + "…"


def _present(site: Mapping[str, Any], strategy: Optional[Mapping[str, Any]]) -> tuple[Optional[tuple], str]:
    if strategy and strategy.get("status") == "active":
        slots = site_model.rule_slots(strategy.get("rules") or ())
        return (tuple(slots), f"the strategy running now ('{_named(strategy.get('name'))}')") if slots is not None else (None, "a strategy whose rules depend on prices")
    mode = site.get("energy_mode")
    if mode == "forced":
        return tuple(site.get("time_slots") or ()), "the time slots set now"
    if mode in (None, SELF_CONSUMPTION):
        return (), "self-consumption (no time slots)"
    return None, f"the '{mode}' mode"


def _ending(settings_end: Optional[Mapping[str, Any]]) -> tuple[Optional[datetime], Optional[tuple], str]:
    """When the settings in force end, what the site returns to as slots (None when that cannot be known here), and its name.

    The platform names the mode a site returns to, not its time slots, so only a return to self-consumption can
    be followed; a return to earlier time slots cannot.
    """
    if not settings_end:
        return None, None, ""
    try:
        at = datetime.strptime(str(settings_end.get("at")), STAMP)
    except ValueError:
        return None, None, ""
    back = str(settings_end.get("returns_to") or "")
    return at, (() if back == SELF_CONSUMPTION else None), back


def situation(profile: HomeProfile, site: Mapping[str, Any], status: Mapping[str, Any], readings: Sequence[history.Reading],
              strategy: Optional[Mapping[str, Any]], now: datetime, settings_end: Optional[Mapping[str, Any]] = None) -> Situation:
    """What is known about the site now, each figure with where it came from."""
    live = status.get("soc_pct")
    soc = live if live is not None else site.get("soc_pct")
    if soc is None:
        raise PlanError("the battery's charge is not known right now (no reading from the device); try again in a few minutes")
    stale = live is None or status.get("source") not in (None, "vendor")
    cautions = ("the battery's charge is the last reading the platform kept, not a live one from the device: if it has moved since, so has the plan",) if stale else ()
    if not site.get("timezone"):
        raise PlanError("the site's time zone is not known to the platform, so its hours cannot be placed")
    measured = history.measured_battery(readings)
    capacity, capacity_note = _capacity(profile, measured, site)
    max_kw = float(site.get("max_power_w") or DEFAULT_MAX_KW * 1000) / 1000.0
    export = float(site["export_limit_w"]) / 1000.0 if site.get("export_limit_w") is not None else None      # 0 means nothing may be exported
    platform_floor = site.get("soc_floor_pct")
    forced_floor = float(platform_floor) if platform_floor is not None else DEFAULT_FLOOR_PCT
    seen = history.lowest_soc(readings)
    self_floor = min(max(seen if seen is not None else DEFAULT_FLOOR_PCT, 0.0), forced_floor)
    facts = SiteFacts(capacity_kwh=capacity, max_kw=max_kw, round_trip=measured.round_trip if measured else DEFAULT_ROUND_TRIP,
                      export_limit_kw=export, forced_floor_pct=forced_floor, self_use_floor_pct=self_floor, lag_minutes=PLATFORM_LAG_MINUTES)
    present_slots, label = _present(site, strategy)
    ends_at, after_slots, returns_to = _ending(settings_end)
    if present_slots is not None and ends_at is not None and after_slots is not None:
        label = f"{label} until {ends_at.strftime(STAMP)}, then self-consumption"
    notes = (capacity_note,
             f"round-trip efficiency {facts.round_trip:g} ({'measured' if measured else 'a default: too little history to measure'})",
             f"the platform's floor for a forced discharge is {forced_floor:g}%; on its own the battery has gone down to {self_floor:g}%",
             f"timed instructions are taken to start and end {PLATFORM_LAG_MINUTES} minutes late, as measured on the platform")
    return Situation(zone=str(site["timezone"]), now=now, soc_pct=float(soc), facts=facts, present_slots=present_slots, present_label=label,
                     strategy_running=bool(strategy and strategy.get("status") == "active"), notes=notes, cautions=cautions,
                     ends_at=ends_at, after_slots=after_slots, returns_to=returns_to)


def _scaled(use: Sequence[float], starts: Sequence[datetime], adjustments: Sequence[Mapping[str, Any]]) -> tuple[list, list]:
    """Use with the profile's exceptions applied (days away, guests), and a note for each that touched the period."""
    out, notes = list(use), []
    for item in adjustments:
        hit = [index for index, start in enumerate(starts) if item["from"] <= start.date().isoformat() <= item["to"]]
        if not hit:
            continue
        for index in hit:
            out[index] *= float(item["scale"])
        notes.append(f"use scaled by {item['scale']:g} from {item['from']} to {item['to']}" + (f" ({item['note']})" if item.get("note") else ""))
    return out, notes


def build_forecast(profile: HomeProfile, tariff: Tariff, readings: Sequence[history.Reading], sit: Situation, hours: int,
                   fetch: weather.Fetch) -> tuple[Horizon, list, list]:
    """Use and solar output expected in each half hour of the period, with what each rests on."""
    if not 1 <= hours <= MAX_HOURS:
        raise PlanError(f"a plan covers 1 to {MAX_HOURS} hours")
    if profile.latitude is None or profile.longitude is None:
        raise PlanError("the home's position is not saved: set latitude and longitude with set_home_profile (a suburb's is enough)")
    floor = sit.now.replace(minute=sit.now.minute - sit.now.minute % STEP_MINUTES, second=0, microsecond=0)
    start = floor if floor == sit.now else floor + timedelta(minutes=STEP_MINUTES)
    count = hours * 60 // STEP_MINUTES
    empty = horizon(start, STEP_MINUTES, [0.0] * count, [0.0] * count, clock="local", timezone=sit.zone)
    slots = instants(empty.usage, sit.zone)
    calendar = reference_store().holidays.get(tariff.holidays)
    used = history.consumption(readings, sit.zone, history.standby_kw(readings))
    use, use_label, warnings = typical_use(used, slots, STEP_MINUTES, sit.zone, calendar.dates if calendar else frozenset())
    use, notes = _scaled(use, empty.starts, profile.adjustments)
    if profile.pv_arrays:
        arrays = [Array(a["kwp"], a.get("tilt", weather.DEFAULT_TILT), a.get("facing", weather.equator_facing(profile.latitude))) for a in profile.pv_arrays]
        notes.append("solar arrays as saved in the profile: " + ", ".join(f"{a.kwp:g} kWp" for a in arrays))
    else:
        fitted, note = weather.fit_array(history.generation(readings, sit.zone), profile.latitude, profile.longitude, sit.zone, sit.facts.max_kw, fetch)
        arrays, notes = [fitted], notes + [note]
    solar, solar_label = solar_forecast(profile.latitude, profile.longitude, arrays, slots, STEP_MINUTES, weather.PERFORMANCE_RATIO, None,
                                        sit.now.replace(tzinfo=ZoneInfo(sit.zone)), fetch)     # the plan's own "now", not the computer's clock
    return horizon(start, STEP_MINUTES, use, solar, clock="local", timezone=sit.zone, load_label=use_label, pv_label=solar_label), notes, list(warnings)


def cost(tariff: Tariff, forecast: Horizon, flows: Flows | Dispatch) -> Decimal:
    """The bill for the period on a schedule's grid flows: energy and fixed charges, tax included (below zero: money earned)."""
    paid_exports = any(charge.register == "export" for charge in tariff.charges)
    intervals = tuple(Interval(start, STEP_MINUTES, {"general": bought * STEP_HOURS, **({"export": sold * STEP_HOURS} if paid_exports else {})})
                      for start, bought, sold in zip(forecast.starts, flows.import_kw, flows.export_kw))
    usage = IntervalUsage(intervals=intervals, clock="local", timezone=forecast.usage.timezone, label="the schedule")
    return calculate([tariff], usage, holidays=reference_store().holidays).total_inc_tax


def _way(tariff: Tariff, forecast: Horizon, flows: Flows | Dispatch, capacity: float) -> dict[str, Any]:
    return {"cost": float(cost(tariff, forecast, flows)), "imported_kwh": round(sum(flows.import_kw) * STEP_HOURS, 1),
            "exported_kwh": round(sum(flows.export_kw) * STEP_HOURS, 1), "battery_ends_at_pct": round(flows.soc_kwh[-1] / capacity * PERCENT),
            "battery_lowest_pct": round(min(flows.soc_kwh) / capacity * PERCENT)}


def _tariff(profile: HomeProfile) -> Tariff:
    if not profile.tariff:
        raise PlanError("no tariff is saved for this home yet: ask for the latest electricity bill, read the tariff from it "
                        "(get_home_energy_guide says how) and prove it with check_bill")
    tariff = household_tariff(profile.tariff)
    needed = still_needed(tariff)
    if needed:
        raise PlanError("the saved tariff cannot place use in time yet: " + "; ".join(needed))
    return tariff


def _afterwards(sit: Situation, first_day: date, days: int) -> tuple:
    """What the site runs once time-boxed settings are gone: what it returns to where that is known, else the present windows."""
    then = sit.after_slots if sit.ends_at is not None and sit.after_slots is not None else (sit.present_slots or ())
    return site_model.daily_windows(then, first_day, days, sit.facts.lag_minutes)


def left_alone(sit: Situation, first_day: date, days: int) -> tuple:
    """The windows the site runs if nothing is changed: the present ones, and after time-boxed settings end, what it returns to."""
    present = site_model.daily_windows(sit.present_slots or (), first_day, days, sit.facts.lag_minutes)
    if sit.ends_at is None or not sit.left_alone_is_known:
        return present
    return tuple(slots.clipped(present, before=sit.ends_at) + slots.clipped(_afterwards(sit, first_day, days), after=sit.ends_at))


def set_once(sit: Situation, windows: Sequence[Window], start: datetime, first_day: date, days: int) -> tuple:
    """The windows the site runs if the recommended settings are set now: theirs for the 24 hours they last, then its own again."""
    handed_back = start + timedelta(hours=SETTINGS_HOURS)
    return tuple(slots.clipped(windows, before=handed_back) + slots.clipped(_afterwards(sit, first_day, days), after=handed_back))


def schedules(profile: HomeProfile, tariff: Tariff, sit: Situation, forecast: Horizon) -> Schedules:
    """The site left alone, the cheapest schedule, and the time slots that carry out as much of it as slots can."""
    facts, hours = sit.facts, len(forecast.starts) * STEP_HOURS
    first_day, days = forecast.starts[0].date(), int(hours) // 24 + 2
    load = [kwh / STEP_HOURS for kwh in forecast.load_kwh]
    solar = [kwh / STEP_HOURS for kwh in forecast.pv_kwh]
    soc_kwh = facts.capacity_kwh * sit.soc_pct / PERCENT
    present = site_model.simulate(forecast.starts, STEP_HOURS, load, solar, facts, left_alone(sit, first_day, days), soc_kwh)
    reserve = profile.reserve_percent if profile.reserve_percent is not None else min(DEFAULT_RESERVE_PCT, facts.forced_floor_pct)
    floor_kwh = min(facts.capacity_kwh * reserve / PERCENT, soc_kwh)
    battery = Battery(capacity_kwh=facts.capacity_kwh, charge_kw=facts.max_kw, discharge_kw=facts.max_kw, round_trip_efficiency=facts.round_trip,
                      soc_start_kwh=soc_kwh, soc_min_kwh=floor_kwh, soc_end_kwh=min(max(present.soc_kwh[-1], floor_kwh), facts.capacity_kwh),
                      wear_cost=WEAR_HURDLE)
    result = make_plan([tariff], forecast, battery, Site(export_limit_kw=facts.export_limit_kw), holidays=reference_store().holidays)
    windows, left_out = slots.fitting(slots.recommended_windows(result.plan, forecast, facts), forecast.starts[0])
    recommended = site_model.simulate(forecast.starts, STEP_HOURS, load, solar, facts, windows, soc_kwh)
    once = site_model.simulate(forecast.starts, STEP_HOURS, load, solar, facts, set_once(sit, windows, forecast.starts[0], first_day, days), soc_kwh)
    return Schedules(present, once, recommended, result.plan, windows, left_out, reserve,
                     tuple(line for line in result.warnings if NOT_OURS not in line))


def gains(tariff: Tariff, forecast: Horizon, run: Schedules, stored: tuple[float, float]) -> dict[str, Any]:
    """What the recommended settings are worth against the site left alone, over the whole period.

    Setting them now lasts 24 hours, after which the site is on its own again: that gain decides whether to change
    anything now. Setting each later day's windows in turn is worth the second figure. Two schedules that end
    with different charge are not like for like, and the difference is counted against the recommendation both
    ways: charge it has more of at the cheapest price it could have been put there for, charge it has less of
    at the dearest grid price it could have saved. Selling what the battery would have kept is never a gain.
    """
    cheapest, dearest = stored
    left_alone_cost = cost(tariff, forecast, run.present)

    def gain(flows: Flows) -> tuple[float, float]:
        more = flows.soc_kwh[-1] - run.present.soc_kwh[-1]
        left = more * (cheapest if more >= 0 else dearest)
        return round(float(left_alone_cost - cost(tariff, forecast, flows)) + left, 2), round(left, 2)

    (now, now_left), (daily, daily_left) = gain(run.once), gain(run.recommended)
    return {"gain_of_setting_it_now": now, "gain_if_set_every_day": daily,
            "charge_left_at_the_end_counts": {"setting_it_now": now_left, "set_every_day": daily_left}}


def _recommendation(sit: Situation, worth: Mapping[str, Any], today: Sequence[Window], later: Sequence[Window]) -> dict[str, Any]:
    gain = worth["gain_of_setting_it_now"]
    replayable, better = sit.present_slots is not None, gain >= MIN_GAIN
    if replayable:
        change: Optional[bool] = better
        against = "the site left as it is"
        why = (f"setting these for the next 24 hours is worth {gain:.2f} compared with leaving the site as it is" if better
               else "the present settings are already as good as time slots can do for the next 24 hours: leave them")
    else:
        change = None if better else False
        against = "self-consumption (the present mode cannot be replayed)"
        why = (f"the site is on {sit.present_label}, which cannot be replayed here, so the gain over it is not known; against leaving the "
               f"battery in self-consumption, setting these for the next 24 hours is worth {gain:.2f}" if better
               else f"time slots would not beat self-consumption; whether {sit.present_label} does better cannot be judged here")
    return {"change_settings": change, **worth, "compared_with": against, "why": why,
            "in_words": [slots.in_words(window) for window in today], "later_days": [slots.in_words(window) for window in later]}


def _apply(profile: HomeProfile, sit: Situation, change: Optional[bool], settings: Sequence[Mapping[str, Any]], start: datetime) -> Optional[dict[str, Any]]:
    """The call that carries the plan out, for the assistant to make after the owner's yes; None when there is nothing to set.

    Offered when a change is recommended, and also when the settings in force end inside the next 24 hours:
    the owner may then want the plan to carry on from there.
    """
    ends = sit.ends_at if sit.ends_at is not None and sit.ends_at < start + timedelta(hours=SETTINGS_HOURS) else None
    if change is False and not (ends is not None and settings):
        return None
    minutes = SETTINGS_HOURS * 60
    if settings:
        arguments = {"site_id": profile.site_id, "mode": "forced", "time_slots": list(settings), "duration_minutes": minutes}
        note = (f"only after the owner says yes. The slots are set {sit.facts.lag_minutes} minutes early to run on time, last 24 hours, "
                "and the site then returns to its previous mode: plan again before they run out")
        if change is False and ends is not None:
            note += f". Not a gain over the present settings: they end at {ends.strftime(STAMP)}, and this carries the plan on from there"
    elif sit.present_slots:
        arguments = {"site_id": profile.site_id, "mode": SELF_CONSUMPTION, "duration_minutes": minutes}
        note = ("only after the owner says yes. For the next 24 hours the battery does best without time slots: covering the home and "
                "storing spare solar. The site then returns to its previous mode: plan again before that")
    else:
        return None
    call: dict[str, Any] = {"tool": "set_energy_mode", "arguments": arguments, "note": note}
    if sit.strategy_running:
        call["first"] = {"tool": "end_strategy", "arguments": {"site_id": profile.site_id},
                         "note": "a strategy is running and set_energy_mode is refused until it is stopped; stopping it needs the owner's yes too"}
    return call


def _review_by(start: datetime, hours: int, sit: Situation) -> str:
    moment = start + timedelta(hours=min(SETTINGS_HOURS, hours)) - REVIEW_BEFORE_END
    if sit.ends_at is not None:
        moment = min(moment, max(sit.ends_at - REVIEW_BEFORE_END, start))
    return moment.strftime(STAMP)


def _cautions(profile: HomeProfile, sit: Situation, run: Schedules, settings_end: Optional[Mapping[str, Any]]) -> list[str]:
    """What the figures of this plan rest on that the owner should hear."""
    lines = []
    if sit.present_slots is None:
        lines.append(f"the site is on {sit.present_label}, which cannot be replayed here: 'present_settings' shows self-consumption instead, "
                     "so the gain is against that, not against what the site does now")
    lines.extend(sit.cautions)
    if not profile.tariff_confirmed_by_bill:
        lines.append("the tariff has not been confirmed by reproducing a bill (check_bill): every figure rests on it as saved")
    elif profile.tariff_untested:
        lines.append("the bill that confirmed the tariff had no line for: " + ", ".join(profile.tariff_untested) +
                     ". Those rates rest on the tariff as saved")
    lowest = min(run.recommended.soc_kwh) / sit.facts.capacity_kwh * PERCENT
    if lowest < run.reserve_pct - 0.5:
        lines.append(f"the reserve of {run.reserve_pct:g}% limits what the plan buys and sells; it is not a setting on the device. Covering the "
                     f"home on its own, the battery is forecast to go down to {lowest:.0f}% under the recommended settings: a backup reserve "
                     "has to be set in the inverter's own app")
    if run.left_out:
        lines.append(f"{run.left_out} short window(s) of the first day were left out: one setting holds {MAX_SLOTS} time slots")
    if settings_end and sit.ends_at is not None and not sit.left_alone_is_known and sit.present_slots is not None:
        lines.append(f"{settings_end.get('what', 'the present settings')} ends at {sit.ends_at.strftime(STAMP)} and the site then returns to "
                     f"'{sit.returns_to}', whose time slots the platform does not report: 'present_settings' takes the present ones to "
                     "continue, so what the site does after that time is not in the comparison")
    return lines


def make(profile: HomeProfile, site: Mapping[str, Any], status: Mapping[str, Any], readings: Sequence[history.Reading],
         strategy: Optional[Mapping[str, Any]], now: datetime, hours: int = 48, fetch: weather.Fetch = weather.fetch_json,
         settings_end: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The plan as a reply: three ways priced, the settings to apply, and everything it rests on."""
    if not 1 <= hours <= MAX_HOURS:
        raise PlanError(f"a plan covers 1 to {MAX_HOURS} hours")
    tariff = _tariff(profile)
    sit = situation(profile, site, status, readings, strategy, now, settings_end)
    try:
        forecast, notes, warnings = build_forecast(profile, tariff, readings, sit, hours, fetch)
        run = schedules(profile, tariff, sit, forecast)
        capacity = sit.facts.capacity_kwh
        ways = {"present_settings": _way(tariff, forecast, run.present, capacity),
                "recommended_settings": _way(tariff, forecast, run.recommended, capacity),
                "best_schedule": _way(tariff, forecast, run.best, capacity)}
        use = outlook.use(tariff, forecast, run.recommended)
        stored = outlook.stored_energy_prices(tariff, forecast, run.recommended, sit.facts.round_trip ** 0.5)
        worth = gains(tariff, forecast, run, stored)
    except (ForecastError, BillError, QuantityError, UsageError) as error:
        raise PlanError(str(error)) from error
    start = forecast.starts[0]
    today, later = slots.first_day(run.windows, start)
    recommendation = _recommendation(sit, worth, today, later)
    ending = {**settings_end, "what_follows_is_priced": sit.left_alone_is_known} if settings_end and sit.ends_at is not None else None
    return {
        "site_id": profile.site_id, "currency": tariff.currency,
        "period": {"from": start.strftime(STAMP), "hours": hours, "timezone": sit.zone, "step_minutes": STEP_MINUTES},
        "tariff": summary(tariff, profile.tariff_confirmed_by_bill, profile.tariff_untested),
        "forecast": {"use_kwh": round(sum(forecast.load_kwh), 1), "solar_kwh": round(sum(forecast.pv_kwh), 1),
                     **outlook.solar(readings, forecast, sit.zone), "use": forecast.load_label, "solar": forecast.pv_label},
        "battery_now_pct": round(sit.soc_pct, 1),
        "present_settings_are": sit.present_label, "present_settings_end": ending,
        "ways_reading": WAYS_READING, "ways": ways,
        "gain_reading": ("both gains are over the whole period, against the site left alone. gain_of_setting_it_now: the recommended "
                         "settings set now, for the 24 hours they last, the site then on its own again; it decides change_settings. "
                         "gain_if_set_every_day: each later day's windows set in turn as well. A difference in the charge left at the "
                         f"end is counted against the recommendation: more charge at the cheapest price it could be put back for "
                         f"({stored[0]:.4f} per kWh), less charge at the dearest grid price it could have saved ({stored[1]:.4f} per kWh)"),
        "recommendation": recommendation,
        "apply": _apply(profile, sit, recommendation["change_settings"], slots.time_slots(run.windows, sit.facts, start), start),
        "use": use,
        "review_by": _review_by(start, hours, sit),
        "assumptions": [*sit.notes, *notes, f"the plan buys and sells nothing that takes the battery below {run.reserve_pct:g}% (the reserve); "
                                            "covering the home, the device itself can still run lower",
                        f"the battery is not cycled for less than {WEAR_HURDLE:g} per kWh discharged"],
        "warnings": list(dict.fromkeys([*warnings, *_cautions(profile, sit, run, settings_end), *run.warnings])),
    }


__all__ = ["Schedules", "Situation", "build_forecast", "cost", "gains", "left_alone", "make", "schedules", "set_once", "situation"]
