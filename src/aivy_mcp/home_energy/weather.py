"""Sunlight on the panels: the forecast for the plan, and the recent past to size the array from what it produced.

The only request made is to Open-Meteo, a free weather service. It is sent the position rounded to 0.1 degree
(about 10 km) and the panels' tilt and direction, nothing else.
"""
from __future__ import annotations

import urllib.parse
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping, Optional

from aivy_mcp.home_energy import fetching
from aivy_mcp.tariffkit.plan_inputs import STANDARD_SUNLIGHT, UTC, WEATHER_PLACES, WEATHER_STEP_MINUTES, WEATHER_URL, Array, ForecastError, Series, spread
from aivy_mcp.tariffkit.usage import IntervalUsage, instants

Fetch = Callable[[str], Mapping[str, Any]]
PAST_DAYS = 7
PERFORMANCE_RATIO = 0.8
DEFAULT_TILT = 20.0
MIN_SUNLIGHT = 100.0                                   # W/m2: a dimmer half hour says little about the array's size
CLIPPED_SHARE = 0.9                                    # output this close to the inverter's limit may have been held back
MIN_HALF_HOURS = 12
USER_AGENT = "aivy-mcp (home energy plan)"


def fetch_json(url: str) -> Mapping[str, Any]:
    """The weather service's answer to one request. A failure is a ForecastError the tool can report."""
    try:
        return fetching.get_json(url, {"Accept": "application/json", "User-Agent": USER_AGENT}, "the weather service")
    except fetching.Unanswered as error:
        raise ForecastError(f"{error}. Without a sunlight forecast no plan is made: give the solar arrays in the profile and try again later") from error


def equator_facing(latitude: float) -> float:
    return 0.0 if latitude < 0 else 180.0


def past_sunlight(latitude: float, longitude: float, array: Array, days: int, fetch: Fetch) -> Series:
    """Sunlight on the panels over the last `days` days, in W/m2, as quarter-hour averages."""
    query = urllib.parse.urlencode({
        "latitude": round(latitude, WEATHER_PLACES), "longitude": round(longitude, WEATHER_PLACES), "minutely_15": "global_tilted_irradiance",
        "tilt": array.tilt, "azimuth": (array.facing % 360.0) - 180.0,          # the service counts from south: 0 south, -90 east, 90 west
        "past_days": days, "forecast_days": 1, "timeformat": "unixtime", "timezone": "UTC"})
    answer = fetch(f"{WEATHER_URL}?{query}")
    try:
        block = answer["minutely_15"]
        pairs = [(datetime.fromtimestamp(int(stamp), UTC), value) for stamp, value in zip(block["time"], block["global_tilted_irradiance"])]
    except (KeyError, TypeError, ValueError) as error:
        raise ForecastError(f"the weather service's answer could not be read: {str(answer)[:200]}") from error
    kept = [(stamp - timedelta(minutes=WEATHER_STEP_MINUTES), float(value)) for stamp, value in pairs if value is not None]
    return Series(tuple(stamp for stamp, _ in kept), WEATHER_STEP_MINUTES, tuple(max(value, 0.0) for _, value in kept), "past sunlight")


def fit_array(generation: IntervalUsage, latitude: float, longitude: float, zone: str, ac_limit_kw: Optional[float],
              fetch: Fetch = fetch_json) -> tuple[Array, str]:
    """One array that stands for the home's panels, sized from what they produced under the sunlight there was.

    Owners rarely know tilt and direction, and a size typed into a platform is often the inverter's. The fit puts
    the panels at 20 degrees facing the equator and finds the size that explains the last week's output, leaving
    out half hours that were dim or close to the inverter's limit.
    """
    array = Array(1.0, DEFAULT_TILT, equator_facing(latitude))
    sun = past_sunlight(latitude, longitude, array, PAST_DAYS, fetch)
    if not sun.starts:
        raise ForecastError("the weather service returned no past sunlight; give the solar arrays in the profile instead")
    first, last = sun.starts[0], sun.starts[-1] + timedelta(minutes=WEATHER_STEP_MINUTES)
    moments = instants(generation, zone)
    covered = [(moment, interval) for moment, interval in zip(moments, generation.intervals)
               if first <= moment and moment + timedelta(minutes=interval.minutes) <= last]
    produced = expected = 0.0
    used = 0
    sunlight = spread(sun, [moment for moment, _ in covered], generation.intervals[0].minutes) if covered else ()
    for (_, interval), watts in zip(covered, sunlight):
        hours = interval.minutes / 60.0
        kwh = interval.kwh.get("general", 0.0)
        if watts < MIN_SUNLIGHT or (ac_limit_kw and kwh / hours >= CLIPPED_SHARE * ac_limit_kw):
            continue
        produced, expected, used = produced + kwh, expected + watts / STANDARD_SUNLIGHT * PERFORMANCE_RATIO * hours, used + 1
    if used < MIN_HALF_HOURS or expected <= 0 or produced <= 0:
        raise ForecastError("there is too little sunny history to size the solar array from; give pv_arrays in the profile (kWp, tilt, facing)")
    fitted = Array(round(produced / expected, 2), array.tilt, array.facing)
    note = (f"solar array: sized from {used} half hours of measured output as {fitted.kwp:g} kWp at {fitted.tilt:g} degrees facing "
            f"{'north' if fitted.facing == 0 else 'south'} (one array standing for all panels; performance ratio {PERFORMANCE_RATIO:g})")
    return fitted, note
