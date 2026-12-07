"""What is remembered about a home between conversations: its tariff and the facts a plan needs.

Kept on the owner's computer next to the API key (``~/.aivy/homes/<site>/profile.json``, readable by the
owner only). Nothing here is sent anywhere. The position is rounded to 0.1 degree, enough for a weather
forecast and no more. Names, addresses, account and meter numbers have no field, and the tariff is stored as
the field-by-field copy `records.clean` makes, which refuses anything else.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from aivy_mcp.home_energy import files, records
from aivy_mcp.home_energy.tariffs import household_tariff

SITE_ID = re.compile(r"[a-z0-9_]+:[A-Za-z0-9][A-Za-z0-9_.\-]*")
FOLDER_SEPARATOR = "@"                                 # not a character of a site id, so two ids never share a folder
POSITION_PLACES = 1
MAX_ARRAYS = 6
MAX_ADJUSTMENTS = 30
MAX_UNTESTED = 60
SCALE_RANGE = (0.0, 5.0)
NOTE_LIMIT = 200
NOTES_LIMIT = 500
FIELDS = ("tariff", "tariff_confirmed_by_bill", "tariff_untested", "latitude", "longitude", "pv_arrays", "reserve_percent", "battery_kwh",
          "adjustments", "notes")
PROOF_FIELDS = ("tariff_confirmed_by_bill", "tariff_untested")       # set by check_bill only, never by the caller
CLEARABLE = tuple(name for name in FIELDS if name not in PROOF_FIELDS)


@dataclass(frozen=True)
class HomeProfile:
    site_id: str
    tariff: Optional[Mapping[str, Any]] = None       # a tariff record, as get_home_energy_guide describes it
    tariff_confirmed_by_bill: bool = False            # true once check_bill reproduced a bill with it
    tariff_untested: tuple = ()                       # charges of the tariff the confirming bill had no line for
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    pv_arrays: tuple = ()                             # ({"kwp", "tilt", "facing"}, ...); empty: fitted from measured output
    reserve_percent: Optional[float] = None           # charge the plan never schedules below (backup); None: the platform's floor
    battery_kwh: Optional[float] = None               # usable energy; None: measured from the history
    adjustments: tuple = ()                           # ({"from", "to", "scale", "note"}, ...): days when use differs from habit
    notes: str = ""
    updated: str = ""


def homes_dir() -> Path:
    return Path(os.environ.get("AIVY_HOME") or Path.home() / ".aivy") / "homes"


def site_dir(site_id: str) -> Path:
    if not isinstance(site_id, str) or not SITE_ID.fullmatch(site_id) or ".." in site_id:
        raise ValueError("the site id must look like vendor:station_id, as list_sites gives it")
    return homes_dir() / site_id.replace(":", FOLDER_SEPARATOR)


def path_for(site_id: str) -> Path:
    return site_dir(site_id) / "profile.json"


def _number(value: Any, name: str, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be a number") from error
    if not low <= number <= high:
        raise ValueError(f"{name} must be between {low:g} and {high:g}")
    return number


def _arrays(raw: Any) -> tuple:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or len(raw) > MAX_ARRAYS:
        raise ValueError(f"pv_arrays must be a list of at most {MAX_ARRAYS} arrays")
    out = []
    for item in raw:
        if not isinstance(item, Mapping) or "kwp" not in item:
            raise ValueError("each solar array needs its size in kWp")
        kwp = _number(item["kwp"], "an array's kWp", 0.0, 1000.0)
        if kwp <= 0:
            raise ValueError("an array's kWp must be above zero")
        array = {"kwp": kwp, "tilt": _number(item.get("tilt", 20.0), "an array's tilt", 0.0, 90.0)}
        if item.get("facing") is not None:
            array["facing"] = _number(item["facing"], "an array's facing", 0.0, 360.0) % 360.0
        out.append(array)
    return tuple(out)


def _adjustments(raw: Any) -> tuple:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or len(raw) > MAX_ADJUSTMENTS:
        raise ValueError(f"adjustments must be a list of at most {MAX_ADJUSTMENTS} entries")
    out = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("each adjustment is an object with from, to and scale")
        try:
            first, last = date.fromisoformat(str(item["from"])), date.fromisoformat(str(item["to"]))
        except (KeyError, ValueError) as error:
            raise ValueError("an adjustment needs from and to as YYYY-MM-DD") from error
        if last < first:
            raise ValueError("an adjustment's last day is before its first day")
        scale = _number(item.get("scale", 1.0), "an adjustment's scale", *SCALE_RANGE)
        out.append({"from": first.isoformat(), "to": last.isoformat(), "scale": scale, "note": str(item.get("note", ""))[:NOTE_LIMIT]})
    return tuple(out)


def _checked(name: str, value: Any) -> Any:
    """One field, validated and in the form it is stored in."""
    if value is None:
        return None
    if name == "tariff":
        copy = records.clean(value)                            # only what a household tariff holds: nothing rides along
        household_tariff(copy, allow_unmodelled=True)          # a plan is refused later while parts are not captured; the proof is kept
        return copy
    if name == "tariff_confirmed_by_bill":
        return bool(value)
    if name == "tariff_untested":
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) > MAX_UNTESTED:
            raise ValueError("the charges a bill did not test must be a short list of names")
        return tuple(str(item)[:records.TEXT_LIMIT] for item in value)
    if name == "latitude":
        return round(_number(value, "latitude", -90.0, 90.0), POSITION_PLACES)
    if name == "longitude":
        return round(_number(value, "longitude", -180.0, 180.0), POSITION_PLACES)
    if name == "pv_arrays":
        return _arrays(value)
    if name == "reserve_percent":
        return _number(value, "the reserve (per cent)", 0.0, 100.0)
    if name == "battery_kwh":
        number = _number(value, "the battery's usable kWh", 0.0, 1000.0)
        if number <= 0:
            raise ValueError("the battery's usable kWh must be above zero")
        return number
    if name == "adjustments":
        return _adjustments(value)
    text = " ".join(str(value).split())
    if len(text) > NOTES_LIMIT or records.ID_LIKE.search(text):
        raise ValueError(f"notes are a line or two of at most {NOTES_LIMIT} characters, without account, meter or phone numbers")
    return text


def changed(current: Optional[HomeProfile], site_id: Optional[str] = None, **changes: Any) -> HomeProfile:
    """A new profile: `current` with the given fields replaced. A field left out keeps its value; None leaves it as it is."""
    unknown = sorted(set(changes) - set(FIELDS))
    if unknown:
        raise ValueError("unknown profile fields: " + ", ".join(unknown))
    base = current or HomeProfile(site_id=site_id or "")
    site_dir(base.site_id)                                 # refuses a site id that is not one
    if site_id and current and site_id != current.site_id:
        raise ValueError("a profile belongs to one site id; start a new one for another site")
    fresh = {name: _checked(name, value) for name, value in changes.items() if value is not None}
    if "tariff" in fresh:                                  # a new tariff is unproven until a bill reproduces it
        fresh = {"tariff_confirmed_by_bill": False, "tariff_untested": (), **fresh}
    return replace(base, **fresh, updated=datetime.now(timezone.utc).isoformat(timespec="seconds"))


def cleared(current: Optional[HomeProfile], names: Sequence[str]) -> Optional[HomeProfile]:
    """`current` with the named fields back to nothing. Clearing the tariff clears its proof with it."""
    unknown = sorted(set(names) - set(CLEARABLE))
    if unknown:
        raise ValueError(f"{', '.join(unknown)} cannot be cleared; the fields are: {', '.join(CLEARABLE)}")
    if current is None or not names:
        return current
    blank = HomeProfile(site_id=current.site_id)
    reset = {name: getattr(blank, name) for name in names}
    if "tariff" in reset:
        reset.update(tariff_confirmed_by_bill=False, tariff_untested=())
    return replace(current, **reset, updated=datetime.now(timezone.utc).isoformat(timespec="seconds"))


def load(site_id: str) -> Optional[HomeProfile]:
    path = path_for(site_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"the saved profile for {site_id} cannot be read ({type(error).__name__}); save it again with set_home_profile") from error
    if not isinstance(raw, dict) or raw.get("site_id") not in (None, site_id):
        raise ValueError(f"the saved profile in the folder of {site_id} is not this site's; save it again with set_home_profile")
    known = {name: raw[name] for name in FIELDS if raw.get(name) is not None}
    return replace(changed(None, site_id=site_id, **known), updated=str(raw.get("updated", "")),
                   tariff_confirmed_by_bill=bool(raw.get("tariff_confirmed_by_bill", False)),
                   tariff_untested=tuple(str(item) for item in raw.get("tariff_untested") or ())[:MAX_UNTESTED])


def save(profile: HomeProfile) -> HomeProfile:
    """Write the profile for its owner only."""
    files.private_folder(homes_dir())
    files.write_private(path_for(profile.site_id), asdict(profile))
    return profile


def public(profile: HomeProfile) -> dict[str, Any]:
    """The profile as a reply shows it: everything except the full tariff record, which is long."""
    tariff = profile.tariff or {}
    return {"site_id": profile.site_id, "has_tariff": bool(profile.tariff), "tariff_name": tariff.get("name"),
            "tariff_provider": tariff.get("provider"), "tariff_confirmed_by_bill": profile.tariff_confirmed_by_bill,
            "tariff_charges_not_on_the_bill": list(profile.tariff_untested),
            "latitude": profile.latitude, "longitude": profile.longitude, "pv_arrays": list(profile.pv_arrays),
            "reserve_percent": profile.reserve_percent, "battery_kwh": profile.battery_kwh,
            "adjustments": list(profile.adjustments), "notes": profile.notes, "updated": profile.updated}
