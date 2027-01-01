# SPDX-License-Identifier: Apache-2.0
"""Resource accounting for one episode (plan sections 4 A2 and 16).

A budget has three parts: the limits frozen in the task, what has been
charged for work that happened, and what is reserved for work that was
accepted and has not finished. Remaining is the limit less both. Actual cost
is charged even when it exceeds what was reserved, so a budget can end below
zero; it is reported as zero and nothing more is dispatched.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

COUNTS = ("turns", "proposals", "promotions", "trials", "tokens_in", "tokens_out", "spend_micros")
AMOUNTS = ("cpu_seconds", "wall_seconds")
FIELDS = COUNTS + AMOUNTS

# Budget member of the task -> the resources it limits.
LIMITS: Mapping[str, tuple[str, ...]] = {
    "max_turns": ("turns",),
    "max_proposals": ("proposals",),
    "max_promotions": ("promotions",),
    "max_trials": ("trials",),
    "max_cpu_seconds": ("cpu_seconds",),
    "max_wall_seconds": ("wall_seconds",),
    "max_tokens": ("tokens_in", "tokens_out"),
    "max_spend_micros": ("spend_micros",),
}

Resources = dict[str, Any]


def total(*parts: Mapping[str, Any]) -> Resources:
    """Sum resource records member by member, dropping zeros."""
    out: Resources = {}
    for part in parts:
        for name, value in part.items():
            if name not in FIELDS:
                raise ValueError(f"unknown resource '{name}'")
            out[name] = out.get(name, 0) + value
    return {name: out[name] for name in FIELDS if out.get(name)}


def less(whole: Mapping[str, Any], part: Mapping[str, Any]) -> Resources:
    """``whole`` minus ``part``. Never negative: releasing more than is held is a bug."""
    out = dict(whole)
    for name, value in part.items():
        left = out.get(name, 0) - value
        if left < 0:
            raise ValueError(f"cannot release more '{name}' than is held")
        out[name] = left
    return {name: out[name] for name in FIELDS if out.get(name)}


@dataclass(frozen=True)
class Budget:
    limits: Mapping[str, Any]
    charged: Mapping[str, Any] = field(default_factory=dict)
    reserved: Mapping[str, Any] = field(default_factory=dict)

    def _left(self, limit: str) -> float:
        used = sum(self.charged.get(name, 0) + self.reserved.get(name, 0) for name in LIMITS[limit])
        return self.limits[limit] - used

    def remaining(self) -> Resources:
        """What is left of each budget the task sets, never below zero.

        A budget the task does not set has no member: absent means unlimited.
        ``max_tokens`` limits input and output together and is reported as
        the one member ``tokens``.
        """
        out: Resources = {}
        for limit, names in LIMITS.items():
            if limit in self.limits:
                name = names[0] if len(names) == 1 else "tokens"
                out[name] = max(self._left(limit), 0)
        return out

    def spent(self, limit: str) -> bool:
        """Whether the task sets ``limit`` and nothing of it is left."""
        return limit in self.limits and self._left(limit) <= 0

    def exhausted(self) -> str | None:
        """The first limit with nothing left, or None."""
        for limit in LIMITS:
            if limit in self.limits and self._left(limit) <= 0:
                return limit
        return None

    def shortfall(self, amount: Mapping[str, Any]) -> str | None:
        """The first limit that cannot cover ``amount`` on top of what is held."""
        for limit, names in LIMITS.items():
            if limit not in self.limits:
                continue
            wanted = sum(amount.get(name, 0) for name in names)
            if wanted and self._left(limit) < wanted:
                return limit
        return None
