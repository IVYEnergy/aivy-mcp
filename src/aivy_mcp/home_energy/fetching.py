"""One way out to the two public services these tools ask (plan data, sunlight): a GET that cannot run away.

An answer is read as it arrives and dropped once it is larger than any real answer could be, or once the whole
request has taken longer than a person would wait. Redirects are not followed: the answer comes from the
address that was asked, or not at all.
"""
from __future__ import annotations

import json
import time
from typing import Any, Mapping, Optional

import httpx

MAX_BYTES = 5_000_000                                  # a page of plans is a few hundred kB, a forecast some tens
DEADLINE_SECONDS = 60.0                                # for one request, however slowly its bytes arrive
TIMEOUT_SECONDS = 30.0                                 # for connecting, and for any one silence on the line
ATTEMPTS = 3
PERMANENT_STATUS = frozenset({400, 404, 406, 422})


class Unanswered(RuntimeError):
    """The service did not give a usable answer. `final` is true when asking again cannot help (it refused the request itself)."""

    def __init__(self, message: str, final: bool = False) -> None:
        super().__init__(message)
        self.final = final


def read(url: str, headers: Mapping[str, str]) -> tuple[int, bytes]:
    """The status and body of one GET, cut off at MAX_BYTES and DEADLINE_SECONDS."""
    started = time.monotonic()
    with httpx.stream("GET", url, headers=dict(headers), timeout=TIMEOUT_SECONDS, follow_redirects=False) as reply:
        chunks, size = [], 0
        for chunk in reply.iter_bytes():
            size += len(chunk)
            if size > MAX_BYTES:
                raise Unanswered("the answer is larger than any real one: it was dropped", final=True)
            if time.monotonic() - started > DEADLINE_SECONDS:
                raise Unanswered("the answer took too long to arrive")
            chunks.append(chunk)
        return reply.status_code, b"".join(chunks)


def get_json(url: str, headers: Mapping[str, str], service: str) -> Mapping[str, Any]:
    """The JSON object a public service answers with, asked a few times; Unanswered says in plain words why there is none."""
    last: Optional[str] = None
    for _ in range(ATTEMPTS):
        try:
            status, body = read(url, headers)
        except Unanswered as error:
            if error.final:
                raise
            last = str(error)
            continue
        except httpx.HTTPError as error:
            last = type(error).__name__
            continue
        if status in PERMANENT_STATUS:
            raise Unanswered(f"{service} refused the request ({status})", final=True)
        if status >= 300:
            last = f"it answered {status}"
            continue
        try:
            answer = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            last = "its answer was not JSON"
            continue
        if isinstance(answer, Mapping):
            return answer
        last = "its answer was not an object"
    raise Unanswered(f"{service} gave no usable answer after {ATTEMPTS} attempts ({last}); try again later")


__all__ = ["Unanswered", "get_json", "read"]
