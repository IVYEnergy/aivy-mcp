"""Copy the tariff calculator that the home-energy tools use into this package.

The calculator (``tariffkit``) is developed in the electricity-tariff-assistant
project: sourced price lists, a bill calculator, bill checking and a battery
planner. aivy-mcp ships the part a household needs, unchanged, so that a fix
made there can be brought over by running this script again:

    python scripts/vendor_tariffkit.py /path/to/electricity-tariff-assistant

It copies the modules listed below into ``src/aivy_mcp/tariffkit`` and the
small reference tables into ``src/aivy_mcp/home_energy/data``, and writes a
manifest with a hash of every file. ``tests/test_tariffkit_vendored.py`` fails
when a copied file no longer matches the manifest, so the copy is never edited
by hand.

Left out on purpose: the command-line tools, plan ranking, the regulator's
reference prices, network tariffs and every business table. The home-energy
tools accept household tariffs only.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from datetime import date
from pathlib import Path

MODULES = (
    "__init__.py", "usage.py", "model.py", "quantities.py", "calc.py", "store.py",
    "plan_model.py", "plan_inputs.py", "plan_prices.py", "plan_solver.py", "planner.py", "plan_report.py",
    "bill_figures.py", "bill_lines.py", "bill_clock.py", "bill_check.py",
    "cdr_client.py", "cdr_plans.py",
)
TABLES = ("public_holidays.json", "retailers.json", "distributors.json", "postcodes.json")
PACKAGE = Path(__file__).resolve().parents[1] / "src" / "aivy_mcp"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copy_all(source: Path) -> dict[str, str]:
    library, tables = source / "scripts" / "tariffkit", source / "data" / "au"
    missing = [str(p) for p in [*(library / m for m in MODULES), *(tables / t for t in TABLES)] if not p.is_file()]
    if missing:
        raise SystemExit("not found in the source: " + ", ".join(missing))
    hashes: dict[str, str] = {}
    for name, origin, target in ([(m, library, PACKAGE / "tariffkit") for m in MODULES]
                                 + [(t, tables, PACKAGE / "home_energy" / "data" / "au") for t in TABLES]):
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin / name, target / name)
        hashes[str((target / name).relative_to(PACKAGE))] = digest(target / name)
    return hashes


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        raise SystemExit(__doc__)
    source = Path(argv[0]).expanduser().resolve()
    hashes = copy_all(source)
    manifest = {"copied_from": "electricity-tariff-assistant (scripts/tariffkit and data/au)", "copied_on": date.today().isoformat(),
                "note": "Do not edit these files here: change them in the tariff project and run scripts/vendor_tariffkit.py again.",
                "files": dict(sorted(hashes.items()))}
    (PACKAGE / "tariffkit" / "_manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    sys.stdout.write(f"copied {len(hashes)} files into {PACKAGE}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
