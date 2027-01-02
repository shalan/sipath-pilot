# SPDX-License-Identifier: Apache-2.0
"""The arithmetic of a calibration report, from the runs the report lists.

A calibration report states its conclusions (a reference, a gain per run, two
ranges per metric, a gating tolerance) beside the observations they were
drawn from. ``derive`` draws them again. The module that writes a report and
the rule that checks one both call it, so a report whose conclusions are not
the ones its own runs give is not a valid report, whoever wrote it.

Everything here is a function of four things the report holds: the costs of
the objective, the reporting resolution, the plan, and the listed runs of one
profile with their ``usable`` flag and their measurements.
"""

from __future__ import annotations

import contextlib
import math
from collections.abc import Mapping, Sequence
from typing import Any

from pilot.controller.grade import CONDITIONS, cost, log_gain

Identity = tuple[Any, ...]


def identity(metric: Mapping[str, Any]) -> Identity:
    return (metric["name"], *(metric.get(member) for member in CONDITIONS))


def scheduled(plan: Mapping[str, Any]) -> list[tuple[int, int]]:
    """(seed, repeat) in the order the runs are made: the repeats first."""
    order = [(plan["repeated_seed"], n) for n in range(int(plan["repeats"]))]
    return order + [(seed, 0) for seed in plan["other_seeds"]]


def _spread(values: Sequence[float | None]) -> float | None:
    if not values or any(value is None for value in values):
        return None
    return max(values) - min(values)  # type: ignore[type-var,operator]


def gain_step(
    costs: Sequence[Mapping[str, Any]],
    resolution: Mapping[str, float],
    reference: Sequence[Mapping[str, Any]] | None,
) -> float | None:
    """The log gain that one reporting step of every cost amounts to at the reference.

    A resolution is stated in the unit the metric is reported in, so each
    step is taken relative to the reported value, whatever unit the objective
    compares in. The bound is ``-ln(1 - step / value)``, which exists only
    while one step is smaller than the value. Where a cost has no resolution,
    or one step reaches the reference value, there is no bound, and None is
    returned: the composite is then not calibrated. The same holds where a
    positive step is so small beside the value that the bound is not a
    positive double: a resolution is never reported as zero.
    """
    if reference is None:
        return None
    terms = []
    for wanted in costs:
        matching = [
            m
            for m in reference
            if m["name"] == wanted["metric"]
            and all(m.get(member) == wanted.get(member) for member in CONDITIONS)
        ]
        step = resolution.get(wanted["metric"])
        if len(matching) != 1 or step is None or not 0 < step < matching[0]["value"]:
            return None
        term = -math.log1p(-step / matching[0]["value"])
        if not term > 0:
            # The step is positive and too small beside the value for a
            # double to tell the two apart. A bound of zero would say that
            # the report resolves every difference, which it does not.
            return None
        terms.append(term)
    bound = sum(terms) / len(terms)
    return bound if bound > 0 else None


def derive(
    costs: Sequence[Mapping[str, Any]],
    resolution: Mapping[str, float],
    plan: Mapping[str, Any],
    runs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """What the listed runs of one profile say.

    ``runs`` are in schedule order. Each has ``seed``, ``repeat``, ``usable``
    and ``measurements``; only a usable run's measurements are read. Returned:

    ``reference``  the costs of the first run, or None if it is not usable or
                   lacks a cost
    ``gains``      the composite log gain of each run against the reference,
                   or None
    ``metrics``    the two ranges of every measured metric
    ``log_gain``   the two ranges of the composite, its resolution and the
                   gating tolerance

    A range needs every planned run. The composite is calibrated only with
    both ranges and a resolution; its tolerance is then the largest of the
    three, and otherwise there is none.
    """
    objective = {"costs": list(costs)}
    reports = [{"measurements": run["measurements"] if run["usable"] else []} for run in runs]
    usable = [bool(run["usable"]) for run in runs]
    complete = len(runs) == len(scheduled(plan))
    repeated = [n for n, run in enumerate(runs) if run["seed"] == plan["repeated_seed"]]
    firsts = [n for n, run in enumerate(runs) if run["repeat"] == 0]

    reference = None
    if runs and usable[0]:
        values = [cost(reports[0], wanted) for wanted in costs]
        if all(value is not None for value in values):
            reference = [
                {**wanted, "value": value} for wanted, value in zip(costs, values, strict=True)
            ]

    gains: list[float | None] = []
    for number in range(len(runs)):
        gain = None
        if reference is not None and usable[number]:
            # A run that lacks a cost has no gain; it leaves the composite uncalibrated.
            with contextlib.suppress(ValueError):
                gain = log_gain(objective, reports[0], reports[number])
        gains.append(gain)

    units: dict[Identity, str] = {}
    for report in reports:
        for metric in report["measurements"]:
            units.setdefault(identity(metric), metric["unit"])

    def values_of(wanted: Identity, chosen: Sequence[int]) -> list[float | None]:
        out: list[float | None] = []
        for number in chosen:
            matching = [m for m in reports[number]["measurements"] if identity(m) == wanted]
            one = len(matching) == 1 and matching[0]["unit"] == units[wanted]
            out.append(matching[0]["value"] if one else None)
        return out

    metrics = []
    for wanted in sorted(units, key=lambda key: tuple(str(part or "") for part in key)):
        repeat_range = _spread(values_of(wanted, repeated)) if complete else None
        seed_range = _spread(values_of(wanted, firsts)) if complete else None
        step = resolution.get(wanted[0])
        measured = repeat_range is not None and seed_range is not None
        entry: dict[str, Any] = {"metric": wanted[0], "unit": units[wanted]}
        entry.update(
            {member: value for member, value in zip(CONDITIONS, wanted[1:], strict=True) if value}
        )
        entry.update(
            calibrated=measured,
            repeat_range=repeat_range,
            seed_range=seed_range,
            resolution=step,
            tolerance=max(repeat_range, seed_range, step or 0.0) if measured else None,  # type: ignore[type-var]
        )
        metrics.append(entry)

    gain_repeat = _spread([gains[n] for n in repeated]) if complete else None
    gain_seed = _spread([gains[n] for n in firsts]) if complete else None
    step = gain_step(costs, resolution, reports[0]["measurements"] if reference else None)
    calibrated = gain_repeat is not None and gain_seed is not None and step is not None
    noise = {
        "calibrated": calibrated,
        "repeat_range": gain_repeat,
        "seed_range": gain_seed,
        "resolution": step,
        "tolerance": max(gain_repeat, gain_seed, step) if calibrated else None,  # type: ignore[type-var]
    }
    return {"reference": reference, "gains": gains, "metrics": metrics, "log_gain": noise}


def between(
    costs: Sequence[Mapping[str, Any]],
    first: Sequence[Mapping[str, Any]] | None,
    other: Sequence[Mapping[str, Any]] | None,
) -> float | None:
    """The composite log gain of another profile's reference run against the first profile's."""
    if first is None or other is None:
        return None
    try:
        return log_gain({"costs": list(costs)}, {"measurements": first}, {"measurements": other})
    except ValueError:
        return None
