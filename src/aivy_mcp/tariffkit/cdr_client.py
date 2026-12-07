"""Client for Australia's public energy plan data (Consumer Data Right product reference data).

The Australian Energy Regulator hosts every retailer's generally available plans at one address, with no
sign-in.  This module only fetches; `cdr_plans.py` turns a fetched plan into a tariff record.
"""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Mapping, Optional, Sequence

BASE = "https://cdr.energymadeeasy.gov.au"
LIST_VERSION = "1"                 # "Get Generic Plans"
DETAIL_VERSION = "3"               # "Get Generic Plan Detail"; versions 1 and 2 are retired
USER_AGENT = "tariffkit/0.1 (energy plan reference data client)"
PAGE_SIZES = (100, 50, 25)             # answers over about 400 kB were regularly cut off in transit; a list that fails is read again in smaller pages
TIMEOUT_SECONDS = 40
ATTEMPTS = 5
BACKOFF_SECONDS = 2.0
PERMANENT_STATUS = (400, 404, 406, 422)


class CdrError(RuntimeError):
    """The plan data service could not be reached or refused the request."""


def _get(url: str, version: str) -> Dict[str, Any]:
    headers = {"x-v": version, "x-min-v": "1", "Accept": "application/json", "User-Agent": USER_AGENT}
    request = urllib.request.Request(url, headers=headers)
    last: Optional[Exception] = None
    for attempt in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                if not response.geturl().startswith("https://"):
                    raise CdrError(f"{url}: redirected away from https ({response.geturl()})")
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code in PERMANENT_STATUS:
                raise CdrError(f"{url}: HTTP {error.code}") from error
            last = error
        except (OSError, http.client.HTTPException, UnicodeDecodeError, json.JSONDecodeError) as error:
            last = error                   # timeouts, resets, a response cut off part-way (IncompleteRead), a garbled body: try again
        time.sleep(BACKOFF_SECONDS * (attempt + 1))
    raise CdrError(f"{url}: no answer after {ATTEMPTS} attempts ({last})")


def list_plans(code: str, fuel: str = "ELECTRICITY", plan_type: str = "ALL", brand: str = "") -> List[Dict[str, Any]]:
    """Every current plan a retailer publishes (summary rows: id, name, customer type, where it is sold).

    `code` is the retailer's address segment; `brand` narrows an address shared by several brands.
    """
    last: Optional[CdrError] = None
    for size in PAGE_SIZES:
        try:
            return _list_pages(code, fuel, plan_type, brand, size)
        except CdrError as error:
            last = error
    assert last is not None
    raise last


def _list_pages(code: str, fuel: str, plan_type: str, brand: str, size: int) -> List[Dict[str, Any]]:
    plans: List[Dict[str, Any]] = []
    page = 1
    while True:
        query = {"fuelType": fuel, "type": plan_type, "effective": "CURRENT", "page": page, "page-size": size}
        if brand:
            query["brand"] = brand
        payload = _get(f"{BASE}/{urllib.parse.quote(code, safe='')}/cds-au/v1/energy/plans?{urllib.parse.urlencode(query)}", LIST_VERSION)
        plans.extend(payload.get("data", {}).get("plans", []))
        if page >= int(payload.get("meta", {}).get("totalPages", 1) or 1):
            return plans
        page += 1


def plan_detail(code: str, plan_id: str) -> Dict[str, Any]:
    """The full published detail of one plan: charges, time windows, feed-in, discounts, fees, conditions."""
    quoted = urllib.parse.quote(plan_id, safe="@")
    payload = _get(f"{BASE}/{urllib.parse.quote(code, safe='')}/cds-au/v1/energy/plans/{quoted}", DETAIL_VERSION)
    if not isinstance(payload.get("data"), dict):
        raise CdrError(f"plan {plan_id}: the answer holds no plan")
    return payload["data"]


def sold_at(plan: Mapping[str, Any], postcode: str = "", distributors: Sequence[str] = ()) -> bool:
    """Whether a plan's published sales area covers a postcode and/or one of the named distribution networks.

    A plan that names networks but lists no postcodes is sold across those networks, so it matches on the
    network alone.  A plan that lists postcodes must list the one asked for.
    """
    geography = plan.get("geography") or {}
    named = [d.lower() for d in geography.get("distributors") or []]
    if distributors and named and not any(want.lower() in have or have in want.lower() for want in distributors for have in named):
        return False
    if not postcode:
        return True
    if postcode in (geography.get("excludedPostcodes") or []):
        return False
    included = geography.get("includedPostcodes") or []
    if included:
        return postcode in included
    return bool(distributors) and bool(named)
