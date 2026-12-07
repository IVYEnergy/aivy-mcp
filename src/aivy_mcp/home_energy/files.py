"""Files kept on the owner's computer: readable by the owner only, and replaced in one step.

What these tools remember (a tariff, a suburb's position, power history already read) describes a household:
when it is home, what it pays. Every folder made here is closed to other users of the computer, and every file
is written to a private temporary file first and then moved into place, so a crash never leaves half of one.
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

OWNER_ONLY = 0o700


def private_folder(folder: Path) -> Path:
    """Make sure the folder exists and is closed to everyone but its owner."""
    folder.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):                         # a file system without permissions (some Windows setups)
        os.chmod(folder, OWNER_ONLY)
    return folder


def write_private(path: Path, content: Any) -> None:
    """Write JSON for the owner only, replacing the file in one step."""
    private_folder(path.parent)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".part-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:   # mkstemp creates the file for the owner only
            json.dump(content, stream, ensure_ascii=False, indent=1)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


__all__ = ["private_folder", "write_private"]
