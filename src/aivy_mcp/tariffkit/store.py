"""The tables: load the data files and look things up in them.

Curated tables (reference prices, tariff caps, network tariffs, holidays, distributors) are small and are all
loaded.  Retail plans fetched from the public plan service live in data/<market>/retail_plans/ and are loaded
one file at a time, because there are thousands of them.

A record that fails its checks is never dropped quietly: it is listed in `Store.problems`.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .calc import Holidays
from .model import Tariff, TariffError, tariff_from_dict
from .usage import IntervalUsage, UsageError, combine, from_daily_shape, scaled_shape

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
DATA_ENVIRONMENT = "TARIFFKIT_DATA"
PLANS_ENVIRONMENT = "TARIFFKIT_PLANS"
PLAN_FOLDER = "retail_plans"
HALF_HOURS_PER_DAY = 48
DAYS_PER_YEAR = 365


class StoreError(LookupError):
    """Something asked for is not in the tables."""


@dataclass(frozen=True)
class Store:
    tariffs: Mapping[str, Tariff]
    references: Tuple[Mapping[str, Any], ...]
    profiles: Mapping[str, Mapping[str, Any]]
    holidays: Mapping[str, Holidays]
    distributors: Tuple[Mapping[str, Any], ...]
    problems: Tuple[str, ...]
    files: Tuple[str, ...]

    def tariff(self, tariff_id: str) -> Tariff:
        if tariff_id not in self.tariffs:
            raise StoreError(f"no tariff with id {tariff_id!r} is in the tables")
        return self.tariffs[tariff_id]

    def find(self, market: str = "", jurisdiction: str = "", distributor: str = "", customer_class: str = "", kind: str = "",
             basis: str = "", on: Optional[date] = None) -> List[Tariff]:
        """Tariffs matching every filter given; `on` keeps only those valid on that day."""
        wanted = self.distributor(distributor)["id"] if distributor else ""
        found = [
            tariff for tariff in self.tariffs.values()
            if (not market or tariff.market == market) and (not jurisdiction or tariff.jurisdiction == jurisdiction)
            and (not wanted or tariff.distributor == wanted) and (not customer_class or tariff.customer_class == customer_class)
            and (not kind or tariff.kind == kind) and (not basis or tariff.extra.get("basis") == basis) and (on is None or tariff.valid_on(on))
        ]
        return sorted(found, key=lambda tariff: tariff.id)

    def reference_prices(self, distributor: str = "", customer_class: str = "", basis: str = "", on: Optional[date] = None) -> List[Mapping[str, Any]]:
        wanted = self.distributor(distributor)["id"] if distributor else ""
        return [
            row for row in self.references
            if (not wanted or row["distributor"] == wanted) and (not customer_class or row["customer_class"] == customer_class)
            and (not basis or row["basis"] == basis) and (on is None or row["valid_from"] <= on.isoformat() <= row["valid_to"])
        ]

    def distributor(self, name: str) -> Mapping[str, Any]:
        """A distribution network by id, name or any spelling used in published plan data."""
        key = name.strip().lower()
        for row in self.distributors:
            if key == row["id"] or key == row["name"].lower() or key in (alias.lower() for alias in row.get("aliases", ())):
                return row
        raise StoreError(f"unknown distribution network {name!r}; known: {', '.join(row['id'] for row in self.distributors)}")

    def profile(self, profile_id: str) -> Mapping[str, Any]:
        if profile_id not in self.profiles:
            raise StoreError(f"no pattern of supply with id {profile_id!r}; known: {', '.join(sorted(self.profiles))}")
        return self.profiles[profile_id]

    def profile_usage(self, profile_id: str, start: date, end: date, annual_kwh: Optional[float] = None) -> IntervalUsage:
        """A published daily pattern repeated from `start` to `end`; resized to `annual_kwh` a year when given."""
        profile = self.profile(profile_id)
        shape = list(profile["half_hourly_kwh"])
        label = f"published pattern {profile_id}"
        if annual_kwh is not None:
            shape, label = scaled_shape(shape, annual_kwh), f"{label}, resized to {annual_kwh:g} kWh a year"
        return from_daily_shape(shape, start, end, register=profile.get("register", "general"), label=label)


def data_dir() -> Path:
    """Where the tables are: the skill's own data folder, unless the TARIFFKIT_DATA environment variable names another."""
    return Path(os.environ.get(DATA_ENVIRONMENT) or DATA_DIR)


def even_usage(register: str, annual_kwh: float, start: date, end: date) -> IntervalUsage:
    """The same use in every half-hour: enough for charges that do not depend on the time of day."""
    each = annual_kwh / DAYS_PER_YEAR / HALF_HOURS_PER_DAY
    return from_daily_shape([each] * HALF_HOURS_PER_DAY, start, end, register=register, label=f"{annual_kwh:g} kWh a year, spread evenly")


def _holidays(raw: Mapping[str, Any]) -> Holidays:
    return Holidays(dates=frozenset(date.fromisoformat(day) for day in raw.get("days", {})),
                    covered_from=date.fromisoformat(raw["covered_from"]), covered_to=date.fromisoformat(raw["covered_to"]))


def _read(path: Path, problems: List[str]) -> Dict[str, Any]:
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        problems.append(f"{path.name}: cannot be read ({error})")
        return {}
    if not isinstance(content, dict):
        problems.append(f"{path.name}: the top level must be an object")
        return {}
    return content


def read_tariffs(records: Iterable[Mapping[str, Any]], origin: str, problems: List[str]) -> Dict[str, Tariff]:
    tariffs: Dict[str, Tariff] = {}
    for record in records:
        try:
            tariff = tariff_from_dict(record)
        except TariffError as error:
            problems.append(f"{origin}: {error}")
            continue
        if tariff.id in tariffs:
            problems.append(f"{origin}: tariff id {tariff.id} appears twice")
        tariffs[tariff.id] = tariff
    return tariffs


def load_store(folder: Optional[Path] = None, plan_files: Sequence[Path] = ()) -> Store:
    """Load every curated table under `folder` (default: `data_dir()`), plus the retail plan files named in `plan_files`."""
    folder = Path(folder) if folder else data_dir()
    problems: List[str] = []
    tariffs: Dict[str, Tariff] = {}
    references: List[Mapping[str, Any]] = []
    profiles: Dict[str, Mapping[str, Any]] = {}
    holidays: Dict[str, Holidays] = {}
    distributors: List[Mapping[str, Any]] = []
    curated = sorted(path for path in folder.glob("*/*.json"))
    for path in list(curated) + [Path(p) for p in plan_files]:
        content = _read(path, problems)
        for tariff_id, tariff in read_tariffs(content.get("tariffs", ()), path.name, problems).items():
            if tariff_id in tariffs:
                problems.append(f"{path.name}: tariff id {tariff_id} is already defined in another file")
            tariffs[tariff_id] = tariff
        references.extend(content.get("reference_prices", ()))
        profiles.update({profile["id"]: profile for profile in content.get("profiles", ())})
        holidays.update({key: _holidays(raw) for key, raw in content.get("holidays", {}).items()})
        distributors.extend(content.get("distributors", ()))
    if not curated:
        problems.append(f"no data files found under {folder}")
    files = tuple(str(path) for path in list(curated) + [Path(p) for p in plan_files])
    return Store(tariffs=tariffs, references=tuple(references), profiles=profiles, holidays=holidays,
                 distributors=tuple(distributors), problems=tuple(problems), files=files)


def _writable(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(dir=folder):
            return True
    except OSError:
        return False


def plan_folders(market: str) -> List[Path]:
    """Folders that may hold fetched plan files for a market, in order of preference.

    The tables' own folder comes first; when the skill is installed somewhere read-only, plan files go to a
    folder under the system's temporary directory instead (TARIFFKIT_PLANS overrides both).
    """
    named = os.environ.get(PLANS_ENVIRONMENT)
    if named:
        return [Path(named) / market.lower()]
    return [data_dir() / market.lower() / PLAN_FOLDER, _private_temp() / market.lower() / PLAN_FOLDER]


def _private_temp() -> Path:
    """A folder under the temporary directory that belongs to this user only."""
    return Path(tempfile.gettempdir()) / f"tariffkit-{getattr(os, 'getuid', lambda: 0)()}"


def _own(path: Path) -> bool:
    """Whether a file is ours: plan files written by someone else on a shared machine are not trusted."""
    return not hasattr(os, "getuid") or path.stat().st_uid == os.getuid()


def plan_file(market: str, distributor_id: str, customer_class: str, writing: bool = False) -> Path:
    """The plan file for one network and customer type: where to write it, or the newest copy to read."""
    name = f"{distributor_id}.{customer_class}.json"
    folders = plan_folders(market)
    if writing:
        return next((folder for folder in folders if _writable(folder)), folders[-1]) / name
    existing = [folder / name for folder in folders if (folder / name).exists() and _own(folder / name)]
    return max(existing, key=lambda path: path.stat().st_mtime) if existing else folders[0] / name


def all_plan_files() -> List[Path]:
    """Every fetched plan file, newest copy of each."""
    newest: Dict[Tuple[str, str], Path] = {}
    for market_folder in sorted(path for path in data_dir().iterdir() if path.is_dir()):
        for folder in plan_folders(market_folder.name):
            for path in sorted(p for p in folder.glob("*.json") if _own(p)):
                key = (market_folder.name, path.name)
                if key not in newest or path.stat().st_mtime > newest[key].stat().st_mtime:
                    newest[key] = path
    return sorted(newest.values())


def stale(store: Store, today: date) -> List[str]:
    """Tariffs and reference prices whose validity ended before `today`: candidates for the yearly update."""
    old = [f"{tariff.id}: valid to {tariff.valid_to}" for tariff in store.tariffs.values() if tariff.valid_to and tariff.valid_to < today]
    old.extend(f"{row['id']}: valid to {row['valid_to']}" for row in store.references if row["valid_to"] < today.isoformat())
    old.extend(f"holidays {key}: covered to {days.covered_to}" for key, days in store.holidays.items() if days.covered_to and days.covered_to < today)
    return sorted(old)


__all__ = [
    "DATA_DIR", "Store", "StoreError", "UsageError", "all_plan_files", "combine", "data_dir", "even_usage", "load_store", "plan_file",
    "plan_folders", "read_tariffs", "stale",
]
