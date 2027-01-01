# SPDX-License-Identifier: Apache-2.0
"""Converting a measured value between units of one dimension.

A cost is compared across reports, so two values must be in one unit before
they are compared. This module knows a small, closed set of units. A unit it
does not know can only be compared with itself, spelled the same way. There
is no guessing: ``0.5 nJ`` and ``1 pJ`` are never compared as 0.5 and 1.

Each known unit is a power of ten of its dimension's base unit, so a
conversion is one multiplication or one division by an exact power of ten.
"""

from __future__ import annotations

import math

DIMENSIONS: dict[str, dict[str, int]] = {
    "time": {"fs": -15, "ps": -12, "ns": -9, "us": -6, "ms": -3, "s": 0},
    "energy": {"aJ": -18, "fJ": -15, "pJ": -12, "nJ": -9, "uJ": -6, "mJ": -3, "J": 0},
    "power": {"pW": -12, "nW": -9, "uW": -6, "mW": -3, "W": 0},
    "area": {"nm^2": -18, "um^2": -12, "mm^2": -6, "cm^2": -4, "m^2": 0},
}
"""Dimension -> unit -> exponent of ten relative to the base unit."""

_EXPONENT = {
    unit: (name, power) for name, units in DIMENSIONS.items() for unit, power in units.items()
}


def dimension(unit: str) -> str | None:
    """The dimension of a known unit, or None."""
    found = _EXPONENT.get(unit)
    return found[0] if found else None


def convert(value: float, unit: str, to: str) -> float | None:
    """``value`` expressed in ``to``, or None if the two units cannot be compared.

    The same spelling always converts, known or not. Otherwise both units
    must be known and of one dimension.
    """
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    if unit == to:
        return float(value)
    source, target = _EXPONENT.get(unit), _EXPONENT.get(to)
    if source is None or target is None or source[0] != target[0]:
        return None
    shift = source[1] - target[1]
    scaled = value * 10**shift if shift >= 0 else value / 10**-shift
    return float(scaled) if math.isfinite(scaled) else None
