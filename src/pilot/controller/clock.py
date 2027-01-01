# SPDX-License-Identifier: Apache-2.0
"""Time as the controller sees it.

The controller never reads the system clock directly. Every timestamp it
records and every deadline it enforces goes through a ``Clock``, so a test can
run a whole campaign, including its timeouts, without waiting.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Protocol

MAX_POLL_SECONDS = 3600.0
"""The longest wait between two polls that is accepted, in seconds.

An hour is far above any useful cadence and far below what a sleep accepts on
every supported platform, so an accepted interval can always be slept.
"""


def interval_problem(seconds: object) -> str | None:
    """What is wrong with ``seconds`` as the wait between two polls, or None.

    The answer completes a sentence whose subject the caller names, such as
    ``--poll-interval``. A value that is no number, not above zero or not a
    number at all (NaN) is one fault; one that is infinite or too long to be
    slept is the other.
    """
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not seconds > 0:
        return "must be a positive number of seconds"
    if not seconds <= MAX_POLL_SECONDS:
        return f"must be at most {MAX_POLL_SECONDS:g} seconds"
    return None


class Clock(Protocol):
    def now(self) -> datetime:
        """Current UTC time, for timestamps that are recorded."""
        ...

    def monotonic(self) -> float:
        """Seconds from an arbitrary origin, for durations and deadlines."""
        ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class ManualClock:
    """A clock that moves only when told to, or when something sleeps on it."""

    def __init__(self, start: datetime | None = None, tick: float = 0.0) -> None:
        self._origin = start or datetime(2027, 1, 4, 9, 0, 0, tzinfo=UTC)
        self._elapsed = 0.0
        self._tick = tick

    def now(self) -> datetime:
        self._elapsed += self._tick
        return self._origin + timedelta(seconds=self._elapsed)

    def monotonic(self) -> float:
        return self._elapsed

    def sleep(self, seconds: float) -> None:
        self._elapsed += max(seconds, 0.0)

    def advance(self, seconds: float) -> None:
        self._elapsed += seconds


def stamp(moment: datetime) -> str:
    """A timestamp in the form every record uses: UTC with a ``Z`` suffix."""
    moment = moment.astimezone(UTC)
    text = moment.strftime("%Y-%m-%dT%H:%M:%S")
    if moment.microsecond:
        text += f".{moment.microsecond:06d}".rstrip("0")
    return text + "Z"
