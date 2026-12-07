"""The household energy tools: the owner's tariff proven from a bill, the home's profile, a plan for the next days.

They sit beside the Developer API tools in server.py and use the same client. Nothing here changes a setting
on a site: a plan comes back with the `set_energy_mode` call that would carry it out, for the assistant to make
after the owner's yes. What is remembered between conversations (tariff, position, history already read) is
kept on the owner's computer under ~/.aivy/homes/.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Awaitable, Callable, Literal, Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field

from aivy_mcp.client import AivyClient, AivyError
from aivy_mcp.home_energy import bills, files, history, planning, plans, profile, review, weather
from aivy_mcp.home_energy.tariffs import household_tariff, still_needed
from aivy_mcp.tariffkit.usage import IntervalUsage

GUIDE = (Path(__file__).parent / "home_energy" / "guide.md").read_text(encoding="utf-8")
HISTORY_DAYS = 28                                      # what a forecast of use is averaged over
HISTORY_FOLDER = "history"
NO_TARIFF = ("no tariff is saved for this home yet. Ask the owner for their latest electricity bill, read the tariff from it "
             "(get_home_energy_guide says how) and prove it with check_bill(tariff, bill, site_id)")
NEXT_STEPS = ("tell the owner the recommendation, what it is worth if the forecasts hold, what it rests on and every warning that matters",
              "only on their yes: call apply.tool with apply.arguments exactly as given (apply.first before it, when present)",
              "then offer to schedule plan_home_energy(mode='review') in the morning, mid-afternoon and at review_by")

# What each tool is called and how it behaves, in the form server.py keeps for every tool:
# (title, read_only, destructive, idempotent, open_world).
HINTS: dict[str, tuple[str, bool, bool, bool, bool]] = {
    "get_home_energy_guide": ("Home energy guide",   True,  False, True, False),
    "find_retail_plan":      ("Published plan",      True,  False, True, True),
    "check_bill":            ("Check a bill",        False, False, True, True),
    "set_home_profile":      ("Home profile",        False, False, True, False),
    "plan_home_energy":      ("Home energy plan",    True,  False, True, True),
}

# server.py has a SiteId of its own; this one is kept here so that this module does not import the server.
SiteId = Annotated[str, Field(description="Site id from list_sites: vendor:station_id, e.g. sungrow:1234567.")]

_client: Callable[[], AivyClient] = AivyClient         # server.py replaces this with its shared client


def use_client(getter: Callable[[], AivyClient]) -> None:
    global _client
    _client = getter


def _now(zone: str) -> datetime:
    """The wall-clock time at the site, without a zone (as the history and the time slots are written)."""
    try:
        return datetime.now(ZoneInfo(zone)).replace(tzinfo=None)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError(f"the site's time zone {zone!r} is not known on this computer (on Windows: pip install tzdata)") from error


def _site_time(site: Mapping[str, Any]) -> tuple[str, datetime]:
    """The site's time zone and the time there now; a site without a zone cannot have its hours placed."""
    zone = site.get("timezone")
    if not isinstance(zone, str) or not zone:
        raise ValueError("the platform does not know this site's time zone, so its hours cannot be placed")
    return zone, _now(zone)


def _history_cache(site_id: str) -> Path:
    """Where finished days of a site's history are kept: a folder closed to everyone but the owner, like those above it."""
    files.private_folder(profile.homes_dir())
    return files.private_folder(files.private_folder(profile.site_dir(site_id)) / HISTORY_FOLDER)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


async def _answer(work: Awaitable[Any]) -> str:
    """A tool's reply as JSON text. Trouble comes back as data the assistant can read, never as an exception."""
    try:
        return _dump(await work)
    except (AivyError, ValueError, LookupError, plans.LookupFailed) as error:
        return _dump({"error": str(error)})
    except OSError as error:                                   # the message would carry a path on this computer: the kind of error is enough
        return _dump({"error": f"a file these tools keep on this computer could not be read or written ({type(error).__name__})"})
    except Exception as error:  # noqa: BLE001 - the tool boundary: replies from outside and arguments from a model can be any shape
        return _dump({"error": f"something unexpected went wrong ({type(error).__name__}); nothing was changed on the site"})


# ── the guide ──

async def get_home_energy_guide() -> str:
    """The guide to running a connected home's battery for the lowest electricity cost, for households. Read it
    once before check_bill, find_retail_plan, set_home_profile or plan_home_energy.

    It says, step by step: ask the owner for their latest electricity bill first; how to read the bill into a
    tariff and prove the reading; how to settle the hours and the clock of each rate; what to save about the
    home; how to present a plan for the next 24 to 72 hours; how to set it after the owner's yes; and how to
    keep watch with a scheduled review that speaks up only when something should change."""
    return GUIDE


# ── the published plan ──

async def _find_plan(retailer: str, plan: Optional[str], postcode: Optional[str], network: Optional[str], plan_id: Optional[str]) -> dict[str, Any]:
    def fetch(url: str, version: str) -> Mapping[str, Any]:
        return plans.fetch_json(url, version)

    if plan_id:
        return await asyncio.to_thread(plans.published, retailer, plan_id, network or "", postcode or "", fetch)
    return await asyncio.to_thread(plans.search, retailer, plan or "", postcode or "", network or "", fetch)


async def find_retail_plan(
    retailer: Annotated[str, Field(description="The retailer's name as the bill prints it, or part of it, e.g. \"Origin\".")],
    plan: Annotated[str | None, Field(description=(
        "Words of the plan's name as the bill prints it, e.g. \"solar boost\". Fewer words match more plans."))] = None,
    postcode: Annotated[str | None, Field(description=(
        "The home's postcode: keeps plans sold there. Use this or network."))] = None,
    network: Annotated[str | None, Field(description=(
        "The distribution network named on the bill, e.g. \"SA Power Networks\" or \"Ausgrid\": needed when a "
        "postcode is served by two networks."))] = None,
    plan_id: Annotated[str | None, Field(description=(
        "A plan_id from an earlier reply: returns that one plan in full instead of searching."))] = None,
) -> str:
    """Find the published electricity plan a household's bill names, to settle what a bill does not print: the
    hours of each rate and the clock they run on. Australia only: every retailer's plans on sale, from the
    Australian Energy Regulator's public data. Sends the retailer and the plan id, nothing about the person.

    Returns up to three matching household plans in full: each charge in words (`described`), what the published
    data leaves out (`caveats`, `not_captured`) and the plan as a tariff record (`tariff`). Further matches are
    named in `more`: narrow with more words, or ask for one by plan_id.

    A published plan is the plan as sold today. The owner may be on earlier rates: take the hours and the clock
    from here and the rates from their bill, then prove the result with check_bill."""
    return await _answer(_find_plan(retailer, plan, postcode, network, plan_id))


# ── the bill ──

async def _measured(site_id: str, site: Mapping[str, Any], figures: Any) -> tuple[Optional[IntervalUsage], Optional[str]]:
    """What the site measured from the first day of the bill until now, or why that cannot be had."""
    if figures.rates_only or figures.start is None:
        return None, "there is no bill period to test the hours against: a plan confirmation prints rates only"
    zone, now = _site_time(site)
    days = (now.date() - figures.start).days + 1
    if days > history.MAX_DAYS:
        return None, (f"the bill's period began more than {history.MAX_DAYS} days ago, further back than the site's history is read: "
                      "the hours were not tested against it")
    if days < 1:
        return None, "the bill's period has not begun: the hours were not tested"
    loaded = await history.load(_client(), site_id, days, now, cache=_history_cache(site_id))
    return history.meter(loaded.readings, zone), loaded.note()


def _saved(site_id: str, tariff: Mapping[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
    """Keep a tariff its bill has proven as the home's own; say why not otherwise."""
    if result.get("basis") == "rates only":
        return {"saved": False, "why": "rates were compared and no bill was recomputed, so nothing is proven. To plan on these rates "
                                       "until the first bill arrives, save the tariff with set_home_profile: it is kept as unconfirmed"}
    if not result.get("reproduced"):
        return {"saved": False, "why": "the bill was not reproduced: correct the tariff or the figures to what is printed, then check again"}
    if not result.get("proven_by_the_bill"):
        return {"saved": False, "why": result.get("proof", "the bill proves no usage rate") + ". To plan on this tariff meanwhile, save it with "
                                       "set_home_profile: it is kept as unconfirmed"}
    hours = result.get("hours_test") or {}
    if hours.get("data_covers_the_period") and hours.get("windows_fit") is False:
        return {"saved": False, "why": "the rates reproduce, but what the site measured does not fall into this tariff's time windows the way the "
                                       "bill prints it: settle the hours or the clock first (hours_test says which clock fits), then check again"}
    untested = list(result.get("untested_charges") or ())
    profile.save(profile.changed(profile.load(site_id), site_id=site_id, tariff=tariff, tariff_confirmed_by_bill=True, tariff_untested=untested))
    return {"saved": True, "as": f"the tariff of {site_id}, confirmed by this bill", "charges_not_on_the_bill": untested}


async def _check_bill(tariff: Mapping[str, Any], bill: Mapping[str, Any] | str, site_id: Optional[str], test_hours: bool) -> dict[str, Any]:
    figures = bills.read(bill)
    usage: Optional[IntervalUsage] = None
    notes: list[str] = []
    if site_id:
        profile.site_dir(site_id)                              # refuses an id that is not one
        site = await _client().site(site_id)                   # the key must be able to see the site a tariff is saved for
        zone = site.get("timezone")
        if zone and tariff.get("timezone") != zone:
            notes.append(f"the tariff is written for {tariff.get('timezone')} and the site is in {zone}: check the tariff's timezone")
        if test_hours:
            usage, skipped = await _measured(site_id, site, figures)
            notes.extend([skipped] if skipped else [])
    elif test_hours:
        raise ValueError("test_hours needs the site_id of the home whose history covers the bill's period")
    result = bills.check(tariff, bill, usage)
    if site_id:
        result["saved"] = _saved(site_id, tariff, result)
    result["notes"] = notes
    return result


async def check_bill(
    tariff: Annotated[dict, Field(description=(
        "The tariff read from the bill, as get_home_energy_guide section 3 describes it: one price list with "
        "`charges`, rates in currency units (not cents), `customer_class` residential."))],
    bill: Annotated[dict | str, Field(description=(
        "The figures printed on the bill and nothing else: `period`, `amounts_include_tax`, the total, and `lines` "
        "(name, quantity, rate, amount). Copy each figure as a string with the decimals printed, e.g. \"45.500\". "
        "No name, address, account or meter number: any other field is refused."))],
    site_id: Annotated[str | None, Field(description=(
        "The home's site id from list_sites. Given, a tariff that reproduces its bill is saved as that home's "
        "tariff, confirmed by the bill."))] = None,
    test_hours: Annotated[bool, Field(description=(
        "true = also test the hours and the clock of each rate against what the site measured over the bill's "
        "period. Needs site_id, and a period that began within the last 35 days."))] = False,
) -> str:
    """Prove a household tariff against the owner's own bill: the bill is recomputed from the tariff and its own
    printed quantities, and every printed rate, quantity and amount, and the total, must come out again.

    `reproduced` true means the reading agrees with the bill; otherwise `problems` and `hints` name the line at
    fault: go back to the bill, never adjust a figure or leave a line out to make it pass. A bill proves the
    charges it has lines for: `untested_charges` names the rest, and `proof` says what was established.
    `ready_for_planning` and `still_needed` say whether a plan can be made on the tariff (hours the bill does not
    print come from find_retail_plan).

    With site_id, a tariff its bill has proven is saved on this computer as that home's tariff (`saved`);
    nothing is saved otherwise. Rates from a plan confirmation (no amounts, no total) are compared and prove
    nothing. Changes nothing on the site."""
    return await _answer(_check_bill(tariff, bill, site_id, test_hours))


# ── the profile ──

def _missing(saved: profile.HomeProfile) -> tuple[list[str], list[str]]:
    """What a plan still needs, and what to keep in mind although nothing stops a plan."""
    missing, cautions = [], []
    if not saved.tariff:
        missing.append("the tariff: ask the owner for their latest electricity bill and prove the reading with check_bill")
    else:
        missing.extend(still_needed(household_tariff(saved.tariff, allow_unmodelled=True)))
        if not saved.tariff_confirmed_by_bill:
            cautions.append("the tariff is not confirmed by a bill: say so with every figure, and check the first bill when it arrives")
    if saved.latitude is None or saved.longitude is None:
        missing.append("the home's position for the sunlight forecast: latitude and longitude of the suburb (kept to 0.1 degree)")
    elif saved.tariff_untested:
        cautions.append("the bill that confirmed the tariff had no line for: " + ", ".join(saved.tariff_untested) + ". Those rates are unproven")
    if saved.reserve_percent is None:
        cautions.append("no backup reserve is saved: ask the owner whether some charge should be kept for a power cut")
    return missing, cautions


async def _set_profile(site_id: str, changes: Mapping[str, Any], clear: tuple) -> dict[str, Any]:
    current = profile.load(site_id)                            # refuses an id that is not one
    wanted = {name: value for name, value in changes.items() if value is not None}
    if not wanted and not clear:
        shown = current or profile.HomeProfile(site_id=site_id)
    else:
        if current is None:
            await _client().site(site_id)                      # a profile is started only for a site this key can see
        shown = profile.save(profile.changed(profile.cleared(current, clear), site_id=site_id, **wanted))
    missing, cautions = _missing(shown)
    return {**profile.public(shown), "ready_for_a_plan": not missing, "missing": missing, "cautions": cautions,
            "kept": "on this computer only, next to the API key (~/.aivy/homes/); the position is rounded to 0.1 degree"}


async def set_home_profile(
    site_id: SiteId,
    tariff: Annotated[dict | None, Field(description=(
        "A household tariff to plan on before a bill has proven it (see get_home_energy_guide). Saved as "
        "unconfirmed; a tariff proven by a bill is saved by check_bill instead."))] = None,
    latitude: Annotated[float | None, Field(description=(
        "Latitude of the home's suburb in degrees (south is negative), for the sunlight forecast. Kept to 0.1."))] = None,
    longitude: Annotated[float | None, Field(description=(
        "Longitude of the home's suburb in degrees (east is positive). Kept to 0.1. Never the street address."))] = None,
    pv_arrays: Annotated[list[dict] | None, Field(description=(
        "Optional solar arrays, each {\"kwp\": size, \"tilt\": degrees from flat, \"facing\": compass bearing the "
        "panels face (0 north, 90 east, 180 south, 270 west)}. Omitted, the array is sized from measured output."))] = None,
    reserve_percent: Annotated[float | None, Field(description=(
        "Battery charge to keep for a power cut, 0 to 100. The plan buys and sells nothing below it; it is not a "
        "setting on the device. Ask the owner."))] = None,
    battery_kwh: Annotated[float | None, Field(description=(
        "The battery's usable energy in kWh. Normally omitted: it is measured from the site's history."))] = None,
    adjustments: Annotated[list[dict] | None, Field(description=(
        "Days when use differs from habit: [{\"from\": \"YYYY-MM-DD\", \"to\": \"YYYY-MM-DD\", \"scale\": 0.3, "
        "\"note\": \"away\"}]. scale multiplies the usual use (0.3 away, 1.5 guests). Replaces the saved list."))] = None,
    notes: Annotated[str | None, Field(description=(
        "A line or two on how the home runs, as the owner said it, for the next conversation. No personal details."))] = None,
    clear: Annotated[list[str] | None, Field(description=(
        "Fields to forget: any of tariff, latitude, longitude, pv_arrays, reserve_percent, battery_kwh, "
        "adjustments, notes."))] = None,
) -> str:
    """What is remembered about a home between conversations, for plan_home_energy: its tariff, the suburb's
    position, the backup reserve, days away or with guests, optional solar and battery figures.

    Called with site_id alone it changes nothing and returns what is saved, `missing` (what a plan still needs)
    and `cautions`. Any other argument is saved; a field left out keeps its value.

    Kept on this computer only, readable by the owner only; nothing is sent anywhere and nothing changes on
    the site. A tariff saved here is unconfirmed until check_bill has reproduced a bill with it."""
    changes = {"tariff": tariff, "latitude": latitude, "longitude": longitude, "pv_arrays": pv_arrays, "reserve_percent": reserve_percent,
               "battery_kwh": battery_kwh, "adjustments": adjustments, "notes": notes}
    return await _answer(_set_profile(site_id, changes, tuple(clear or ())))


# ── the plan and the review ──

async def _live_charge(client: AivyClient, site_id: str) -> tuple[Mapping[str, Any], Optional[str]]:
    """The live reading; when the device does not answer, nothing, and the plan falls back on the last charge the platform kept."""
    try:
        return await client.status(site_id), None
    except AivyError as error:
        return {}, f"no live reading from the device ({error}): the plan starts from the last reading the platform kept"


async def _plan(site_id: str, hours: int, mode: str) -> dict[str, Any]:
    if not isinstance(hours, int) or isinstance(hours, bool) or not 1 <= hours <= planning.MAX_HOURS:
        raise ValueError(f"a plan covers 1 to {planning.MAX_HOURS} hours")
    saved = profile.load(site_id)
    if saved is None or not saved.tariff:
        raise ValueError(NO_TARIFF)
    client = _client()
    site, (status, stale), strategy, energy_mode = await asyncio.gather(
        client.site(site_id), _live_charge(client, site_id), client.strategy(site_id), client.energy_mode(site_id))
    zone, now = _site_time(site)
    loaded = await history.load(client, site_id, HISTORY_DAYS, now, cache=_history_cache(site_id))

    def sunlight(url: str) -> Mapping[str, Any]:
        return weather.fetch_json(url)

    plan = await asyncio.to_thread(planning.make, saved, site, status, loaded.readings, strategy, now, hours, sunlight,
                                   review.settings_end(strategy, energy_mode, zone))
    plan["warnings"] = [*[line for line in (stale, loaded.note()) if line], *plan["warnings"]]
    if mode != "review":
        return {**plan, "next_steps": list(NEXT_STEPS)}
    verdict = review.assess(plan, review.load_state(site_id), now)
    state = verdict.pop("state")
    if verdict["tell_owner"] and state:
        try:
            review.save_state(site_id, state)
        except OSError:                                        # the note only stops the same news being told twice
            verdict["note"] = "what was told could not be written down on this computer, so it may be told again"
    return {"review": verdict, "plan": plan}


async def plan_home_energy(
    site_id: SiteId,
    hours: Annotated[int, Field(description="How far ahead to plan, in hours: 24, 48 or 72 (1 to 72 accepted).")] = 48,
    mode: Annotated[Literal["plan", "review"], Field(description=(
        "plan = the full plan, to present to the owner. review = for a scheduled check: a fresh plan plus `review`, "
        "which says whether the owner should be told anything now."))] = "plan",
) -> str:
    """Plan a home's battery for the next 24 to 72 hours on the owner's own tariff, from the home's usual use at
    each time of day, the weather forecast for its solar panels and the battery's charge now. Calculates only:
    nothing is set, a read key is enough. Needs the tariff saved first (check_bill): without it, ask the owner
    for their latest electricity bill.

    Prices three ways on the same forecast: `present_settings`, `recommended_settings` (time slots replayed as the
    device runs them: the figure to quote) and `best_schedule` (a yardstick). `recommendation` says whether to
    change and what it is worth, `use` when grid power is cheap and solar is spare, `warnings` and `assumptions`
    what the figures rest on. `apply` holds the set_energy_mode call that carries the recommendation out for
    24 hours: make it only after the owner says yes.

    mode=review adds `review`: `advice` none, change or attention, `tell_owner`, and a `message` ready to pass
    on. Run it on a schedule; stay quiet unless tell_owner is true. The first call for a site reads four weeks
    of history and can take half a minute; finished days are then kept on this computer, for the owner only."""
    return await _answer(_plan(site_id, hours, mode))


TOOLS = (get_home_energy_guide, find_retail_plan, check_bill, set_home_profile, plan_home_energy)
