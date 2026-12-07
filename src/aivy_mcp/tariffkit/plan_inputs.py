"""The forecasts a plan is made from: use, solar output and prices, each brought onto the plan's own intervals.

- use: the average of recent days of the same kind at each time of day, from a file of past consumption; or a
  ready-made forecast;
- solar output: from a forecast of sunlight on the panels (Open-Meteo, a free weather service), or a
  ready-made forecast;
- prices: from a file with a price for each interval.

Every series is held as moments in UTC, so files written on different clocks line up.
"""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import timezone as fixed_zone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple
from zoneinfo import ZoneInfo

from .plan_model import PlanError
from .usage import IntervalUsage, UsageError, instants, read_timed_rows

WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
WEATHER_STEP_MINUTES = 15
WEATHER_DAYS_MAX = 16
WEATHER_PLACES = 1                                   # the location is rounded to 0.1 degree (about 10 km) before it is sent
TIMEOUT_SECONDS = 30
MAX_ANSWER_BYTES = 5_000_000                         # a forecast is some tens of kilobytes; more is not a forecast
ATTEMPTS = 3
USER_AGENT = "tariffkit/0.1 (energy planning tool)"
STANDARD_SUNLIGHT = 1000.0                           # W/m2 at which panels give their rated output
HISTORY_DAYS = 28
MIN_DAYS_OF_A_KIND = 2
STALE_HISTORY_DAYS = 14
SATURDAY = 5
MINUTES_PER_DAY = 1440
UTC = fixed_zone.utc


class ForecastError(PlanError):
    """A forecast could not be read or fetched, or does not cover the period."""


@dataclass(frozen=True)
class Series:
    """Values that each hold for `minutes` from their start (UTC): a price, an average power."""

    starts: Tuple[datetime, ...]
    minutes: int
    values: Tuple[float, ...]
    label: str = ""
    column: str = ""


@dataclass(frozen=True)
class Array:
    kwp: float
    tilt: float = 20.0                               # degrees from flat
    facing: float = 0.0                              # compass direction the panels face: 0 north, 90 east, 180 south, 270 west


def spread(series: Series, slots: Sequence[datetime], slot_minutes: int) -> List[float]:
    """The average of a series over each slot (slots are start moments in UTC), minute by minute."""
    if not series.starts:
        raise ForecastError(f"{series.label}: the series is empty")
    origin, step = series.starts[0], timedelta(minutes=series.minutes)
    known = dict(zip(series.starts, series.values))
    averages: List[float] = []
    for slot in slots:
        total = 0.0
        for minute in range(slot_minutes):
            moment = slot + timedelta(minutes=minute)
            value = known.get(origin + step * ((moment - origin) // step))
            if value is None:
                first, last = series.starts[0], series.starts[-1] + step
                raise ForecastError(f"{series.label} does not cover {moment:%Y-%m-%d %H:%M} UTC; it runs from {first:%Y-%m-%d %H:%M} to {last:%Y-%m-%d %H:%M} UTC. "
                                    "Shorten the period or give a longer forecast")
            total += value
        averages.append(total / slot_minutes)
    return averages


def _value(row: Mapping[str, str], column: str, number: int, name: str, negative: bool) -> float:
    text = (row.get(column) or "").strip()
    try:
        value = float(text)
    except ValueError as error:
        raise ForecastError(f"{name}, row {number}: {column} is not a number ({text!r})") from error
    if value != value or value in (float("inf"), float("-inf")) or (value < 0 and not negative):
        raise ForecastError(f"{name}, row {number}: {column} must be a number{'' if negative else ', zero or above'} ({text!r})")
    return value


def read_series(path: Path, columns: Sequence[str], clock: str, timezone: str, negative: bool = False, required: bool = True) -> Optional[Series]:
    """One column of a CSV with a row per interval, as a series; `columns` are the names it may go by."""
    name = Path(path).name
    try:
        starts, minutes, rows = read_timed_rows(Path(path), clock, timezone)
    except UsageError as error:
        raise ForecastError(f"{name}: {error}") from error
    column = next((candidate for candidate in columns if candidate in rows[0]), "")
    if not column:
        if required:
            raise ForecastError(f"{name}: no column named {' or '.join(columns)}; its columns are {', '.join(rows[0])}")
        return None
    values = tuple(_value(row, column, number, name, negative) for number, row in enumerate(rows, start=2))
    return Series(tuple(starts), minutes, values, f"{name} ({column})", column)


def energy_forecast(path: Path, columns: Sequence[str], clock: str, timezone: str, slots: Sequence[datetime], slot_minutes: int) -> Tuple[List[float], str]:
    """A ready-made forecast in kWh per interval (or kW, when the column's name ends in kw), as kWh per plan slot."""
    series = read_series(path, columns, clock, timezone)
    assert series is not None
    in_kw = series.column.lower().endswith("kw")
    power = series if in_kw else Series(series.starts, series.minutes, tuple(value * 60.0 / series.minutes for value in series.values), series.label)
    return [kw * slot_minutes / 60.0 for kw in spread(power, slots, slot_minutes)], f"forecast given in {series.label}"


def _day_kind(moment: datetime, holiday_dates: FrozenSet[date]) -> bool:
    """True for a working day (Monday to Friday, not a public holiday)."""
    return moment.weekday() < SATURDAY and moment.date() not in holiday_dates


def typical_use(history: IntervalUsage, slots: Sequence[datetime], slot_minutes: int, zone_name: str, holiday_dates: FrozenSet[date] = frozenset(),
                days: int = HISTORY_DAYS) -> Tuple[List[float], str, List[str]]:
    """Use expected in each plan slot: the average, at that time of day, of the last `days` days of the same kind.

    Working days and other days are averaged apart; when the history holds too few days of a kind, all days
    are used for it.  Returns kWh per slot, a description of the basis, and warnings.
    """
    zone = ZoneInfo(zone_name)
    moments = [moment.astimezone(zone) for moment in instants(history, zone_name)]
    step = history.intervals[0].minutes
    if any(interval.minutes != step for interval in history.intervals) or MINUTES_PER_DAY % step:
        raise ForecastError("the history must have intervals of one length that divides a day (5, 15, 30 or 60 minutes)")
    newest = moments[-1].date()
    sums: Dict[Tuple[bool, int], float] = defaultdict(float)
    counts: Dict[Tuple[bool, int], int] = defaultdict(int)
    seen: Dict[bool, Set[date]] = {True: set(), False: set()}
    for moment, interval in zip(moments, history.intervals):
        if (newest - moment.date()).days >= days:
            continue
        kind, part = _day_kind(moment, holiday_dates), (moment.hour * 60 + moment.minute) // step
        sums[(kind, part)] += interval.kwh.get("general", 0.0) * 60.0 / step
        counts[(kind, part)] += 1
        seen[kind].add(moment.date())
    parts = MINUTES_PER_DAY // step
    pooled = {part: (sums[(True, part)] + sums[(False, part)], counts[(True, part)] + counts[(False, part)]) for part in range(parts)}
    if any(count == 0 for _, count in pooled.values()):
        raise ForecastError("the history must cover every time of day at least once (one whole day; a few weeks is better)")
    thin = {kind for kind in (True, False) if len(seen[kind]) < MIN_DAYS_OF_A_KIND or any(counts[(kind, part)] == 0 for part in range(parts))}
    forecast: List[float] = []
    used_thin: Set[bool] = set()
    for slot in slots:
        total = 0.0
        for minute in range(slot_minutes):
            moment = (slot + timedelta(minutes=minute)).astimezone(zone)
            kind, part = _day_kind(moment, holiday_dates), (moment.hour * 60 + moment.minute) // step
            if kind in thin:
                used_thin.add(kind)
                total += pooled[part][0] / pooled[part][1]
            else:
                total += sums[(kind, part)] / counts[(kind, part)]
        forecast.append(total / 60.0)
    used = len(seen[True] | seen[False])
    label = f"average of the last {used} days of {history.label or 'the history'} at each time of day, working days and other days apart"
    warnings = [f"the history holds fewer than {MIN_DAYS_OF_A_KIND} {'working' if kind else 'non-working'} days, so the average of all days was used for them"
                for kind in sorted(used_thin)]
    if (slots[0].astimezone(zone).date() - newest).days > STALE_HISTORY_DAYS:
        warnings.append(f"the history ends on {newest}: use may have changed since")
    if any(interval.kwh.get("export", 0.0) > 0 for interval in history.intervals):
        warnings.append("the history has exports, so its kWh is what the grid meter saw (use less solar), not what the site used: "
                        "the forecast of use is too low in daylight hours. Give consumption data instead")
    return forecast, label, warnings


def _get_json(url: str) -> Dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    last: Optional[Exception] = None
    for _ in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                answer = response.read(MAX_ANSWER_BYTES + 1)
            if len(answer) > MAX_ANSWER_BYTES:
                raise ForecastError("the weather service's answer is larger than expected and was not read; give a forecast of solar output in a file instead")
            return json.loads(answer.decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise ForecastError(f"the weather service refused the request ({error.code}): {error.read().decode('utf-8', 'replace')[:200]}") from error
        except (OSError, http.client.HTTPException, UnicodeDecodeError, json.JSONDecodeError) as error:
            last = error
    raise ForecastError(f"the weather service could not be reached ({last}); give a forecast of solar output in a file instead")


def _sunlight(latitude: float, longitude: float, array: Array, days: int, fetch: Callable[[str], Mapping[str, Any]]) -> Series:
    """Forecast sunlight on one array's panels in W/m2, as averages over quarter hours."""
    query = urllib.parse.urlencode({
        "latitude": round(latitude, WEATHER_PLACES), "longitude": round(longitude, WEATHER_PLACES), "minutely_15": "global_tilted_irradiance",
        "tilt": array.tilt, "azimuth": (array.facing % 360.0) - 180.0,               # the service counts from south: 0 south, -90 east, 90 west
        "past_days": 1, "forecast_days": days, "timeformat": "unixtime", "timezone": "UTC"})
    answer = fetch(f"{WEATHER_URL}?{query}")
    try:
        block = answer["minutely_15"]
        pairs = [(datetime.fromtimestamp(int(stamp), UTC), value) for stamp, value in zip(block["time"], block["global_tilted_irradiance"])]
    except (KeyError, TypeError, ValueError) as error:
        raise ForecastError(f"the weather service's answer could not be read: {str(answer)[:200]}") from error
    kept = [(stamp - timedelta(minutes=WEATHER_STEP_MINUTES), float(value)) for stamp, value in pairs if value is not None]   # each value covers the quarter hour before its time
    return Series(tuple(stamp for stamp, _ in kept), WEATHER_STEP_MINUTES, tuple(max(value, 0.0) for _, value in kept), "the weather forecast")


def solar_forecast(latitude: float, longitude: float, arrays: Sequence[Array], slots: Sequence[datetime], slot_minutes: int, performance_ratio: float = 0.8,
                   ac_limit_kw: Optional[float] = None, now: Optional[datetime] = None,
                   fetch: Callable[[str], Mapping[str, Any]] = _get_json) -> Tuple[List[float], str]:
    """Solar output expected in each plan slot, in kWh, from a forecast of sunlight on the panels.

    Output is taken as rated power x sunlight / 1000 W/m2 x a performance ratio (losses in panels, wiring and
    inverter, heat and dirt: 0.8 unless told otherwise), capped at the inverter's AC limit when one is given.
    """
    if not arrays or any(array.kwp <= 0 or not 0 <= array.tilt <= 90 for array in arrays):
        raise ForecastError("each solar array needs a size above zero in kWp and a tilt between 0 and 90 degrees")
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180 or not 0 < performance_ratio <= 1:
        raise ForecastError("the latitude, longitude or performance ratio is out of range")
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    days = (slots[-1].date() - today).days + 2
    if not 1 <= days <= WEATHER_DAYS_MAX:
        raise ForecastError(f"the weather forecast reaches {WEATHER_DAYS_MAX} days ahead and one day back; the period asked for is outside that")
    power = [0.0] * len(slots)
    for array in arrays:
        sunlight = spread(_sunlight(latitude, longitude, array, days, fetch), slots, slot_minutes)
        power = [total + array.kwp * watts / STANDARD_SUNLIGHT * performance_ratio for total, watts in zip(power, sunlight)]
    capped = [min(kw, ac_limit_kw) if ac_limit_kw is not None else kw for kw in power]
    size = sum(array.kwp for array in arrays)
    label = (f"Open-Meteo forecast of sunlight on the panels near {round(latitude, WEATHER_PLACES)}, {round(longitude, WEATHER_PLACES)}; {size:g} kWp; "
             f"performance ratio {performance_ratio:g} (an assumption unless measured)")
    return [kw * slot_minutes / 60.0 for kw in capped], label
