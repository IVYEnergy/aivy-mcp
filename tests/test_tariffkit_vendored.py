"""The tariff calculator under src/aivy_mcp/tariffkit is a copy: it must stay exactly what was copied.

It comes from Ivy Energy's electricity tariff assistant through scripts/vendor_tariffkit.py, which records a
checksum for every file. A change made here by hand would be lost at the next copy and would no longer be the
code the assistant's own tests cover, so it fails this test: change the source and copy again.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "aivy_mcp"
MANIFEST = json.loads((PACKAGE / "tariffkit" / "_manifest.json").read_text(encoding="utf-8"))


def test_every_copied_file_is_as_it_was_copied():
    changed = [name for name, recorded in MANIFEST["files"].items()
               if hashlib.sha256((PACKAGE / name).read_bytes()).hexdigest() != recorded]
    assert changed == [], f"edited by hand: {changed}. Change the tariff assistant and run scripts/vendor_tariffkit.py again"


def test_nothing_was_added_beside_the_copies():
    copied = {name for name in MANIFEST["files"] if name.startswith("tariffkit/")}
    present = {f"tariffkit/{path.name}" for path in (PACKAGE / "tariffkit").glob("*.py")}
    assert present == copied


def test_the_copy_keeps_only_what_a_household_needs():
    """The assistant also carries business network tariffs and regulated price tables; none of that is shipped here."""
    tables = sorted(path.name for path in (PACKAGE / "home_energy" / "data" / "au").glob("*.json"))
    assert tables == ["distributors.json", "postcodes.json", "public_holidays.json", "retailers.json"]
    assert not any("network" in name or "dmo" in name or "vdo" in name for name in tables)
